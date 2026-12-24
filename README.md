# 앱 전체를 Spot으로 운영하는 EKS 샘플

상태가 없는 예매 앱과 상태가 있는 OpenSearch를 3개 AZ에 올리고, Spot 노드를 회수하며 **요청과 데이터를 잃지 않는지** 재는 샘플이다. 구성, 부하, 장애, 판정, 비용, 정리까지 스크립트로 이어진다.

> **실험용이다. 운영 환경에 그대로 쓰지 않는다.** 일부러 장애를 일으키고 노드를 회수한다. 항공편, 예매, 특가는 모두 가짜이고 결제나 외부 예약 시스템과 연결하지 않는다.

| 알고 싶은 것 | 답 |
|---|---|
| 필요한 것 | 이미 있는 VPC, Terraform, kubectl, Helm, Go 1.26, ARM64 이미지를 실행할 수 있는 Docker, AWS CLI와 Session Manager plugin, Python 3, `envsubst`, OpenSSL. 자세한 조건은 [준비](#준비) |
| 배포 순서 | `01-infra` → `00-image` → `02-tunnel` → `03-platform` → `04-fare` → `07-search`. 명령은 [실행](#실행) |
| 예상 비용 | 예매 앱만 평시 부하로 켜 두면 서울 리전에서 시간당 약 $1.7(2026-12-23 추정). OpenSearch를 켜면 시간당 약 $0.8(그중 S3 요청 $0.27. 쉬는 시간을 섞은 평균이라 색인을 계속 넣으면 늘어난다)이 더해지고, 특가와 장애 시험은 따로 더해진다. 시험하는 동안 `scripts/06-cost.sh`로 확인한다 |
| 지우기 | `scripts/99-down.sh`. 지운 뒤 태그와 API로 남은 것이 없는지 확인한다 |
| 결과 | [measurements/README.md](measurements/README.md). 핵심 합격 기준과 이를 바꾼 시점은 [CRITERIA.md](CRITERIA.md) |

## 어디까지 확인했나

| 범위 | 상태 |
|---|---|
| On-Demand와 Spot으로 나눈 이전 구성(A·B안)의 AZ 장애, Spot 회수, 급증 | 끝남. B안은 기준을 채우지 못해 쓰지 않는다 |
| 노드 이미지 비교(AL2023, Bottlerocket) | 끝남. Bottlerocket을 쓴다 |
| 전부 Spot인 예매 앱의 특가, 회수, 예매 대사 | 끝남. 한 달 99.95%는 나쁜 배포를 재지 않아 판정 불가 |
| OpenSearch search 노드의 회수 | 끝남. 색인 유실 0건이지만 조건 셋 중 하나(전부 회수 뒤 조회 p99 1초 이하)에 **미달** |
| OpenSearch의 증설, primary가 있는 노드의 장애 | 시험하지 않았다. search 노드는 AZ마다 1대로 고정이고 ScaledObject가 없다. 특가 부하는 예매 앱에만 걸었다 |
| 외부 신호로 미리 늘리기(5절) | 횟수를 채우지 못해 판정 불가 |
| canary, 앱 하나로 묶은 배포, IPv6, AZ별 NAT 비용 실측 | 재지 않았다 |

시험은 서울 리전의 클러스터 하나에서 며칠 동안 했다. 다른 리전, 다른 규모, 실제 고객 트래픽에서 같은 결과가 나온다는 뜻이 아니다.

## 글마다 볼 폴더

| 주제 | 폴더 |
|---|---|
| 1. Spot 최대 활용과 안정성 | `app-manifests/fare`, `app-manifests/search`, `search`, `platform/nodepools.yaml`, `bench/fare.py`, `bench/search.py`, CRITERIA.md 9~12절 |
| 2. 같은 AZ 라우팅과 비용 | `app-manifests/fare/mesh.yaml`, `platform/istio.yaml`, `terraform/cluster/network.tf`, `terraform/ipv6`, `measurements/eks`, CRITERIA.md 7절 |
| 3. 리소스 최적화와 증설 신호 | `app-manifests/fare/rumour.yaml`, `app-manifests/collector.yaml`, `platform/usage.yaml`, `bench/usage.py`, CRITERIA.md 5절과 13절 |
| 4. 회수 제어기 | `app/guard.go`, `app-manifests/fare/guard.yaml`, `app/booster.go`(이전 구성의 제어기) |
| 5. kro로 묶은 배포 | `kro`, `app-manifests/fare/services.yaml`, `app-manifests/fare/app.yaml`, `app-manifests/fare/canary.yaml` |

## 무엇을 Spot에 두나

| 구성 요소 | 노드 | 사라지면 |
|---|---|---|
| 조회·예매 Pod(`app-manifests/fare/services.yaml`) | NodePool `app`: Spot 우선, 없으면 On-Demand | 새 Pod가 이어받는다. 예매 기록은 DynamoDB에 있다 |
| OpenSearch search replica(`app-manifests/search/zone.yaml`) | NodePool `search`: Spot 우선, 없으면 On-Demand | S3에서 다시 받는다. 조회는 평소에도 On-Demand의 primary, write replica와 나눠 받고, 사라진 동안은 그 둘이 모두 받는다 |
| OpenSearch cluster manager, primary, write replica | NodePool `search-data`: On-Demand, EBS | 이 샘플은 시험하지 않는다 |
| 회수 제어기, Karpenter, KEDA, Istio, CoreDNS, 대기열 | 관리형 노드 그룹 `system`: On-Demand, AZ마다 1대 | 다른 AZ의 복제본이 맡는다. Karpenter, KEDA operator와 metrics server, 회수 제어기는 2개씩, istiod와 CoreDNS는 AZ마다 1개씩 3개다 |

필드마다 쓰는 주체를 하나로 정했다. 둘이 같은 필드를 쓰면 서로 되돌린다.

| 필드 | 주인 |
|---|---|
| 원본 Deployment의 `replicas` | KEDA가 만든 HPA |
| 임시 Deployment의 `replicas`, PDB, NodePool `app`의 `disruption.budgets` | 회수 제어기(`app/guard.go`) |
| 그 밖의 앱 리소스 | kro `ZonalService`(`kro/zonal-service-rgd.yaml`) |
| Karpenter의 SQS 큐 지연(60초) | `scripts/04-fare.sh` |

## 준비

- 이미 있는 VPC. 새 VPC는 만들지 않는다. internet gateway가 있어야 하고, 비어 있는 /22 세 개와 /28 하나가 필요하다.
- **Kubernetes 1.34 이상.** Service의 `trafficDistribution: PreferSameZone`이 필요하다. 이 값은 1.33에서 alpha(기본 꺼짐), 1.34에서 beta(기본 켜짐), 1.35에서 정식이 됐다([feature gate 정의](https://github.com/kubernetes/website/blob/release-1.35/content/en/docs/reference/command-line-tools-reference/feature-gates/PreferSameTrafficDistribution.md)). 1.33 이하라면 `PreferClose`로 바꾼다. 필드 자체는 1.30 alpha, 1.31 beta, 1.33 정식이다. 시험은 1.37에서 했다.
- AWS 자격 증명, Terraform 1.11 이상, kubectl, Helm, Go 1.26, Docker, AWS CLI와 Session Manager plugin, Python 3, `envsubst`(gettext), OpenSSL.
- 이미지는 ARM64다. x86 컴퓨터에서는 Docker가 ARM64 컨테이너를 실행할 수 있어야 한다(QEMU binfmt 등).
- 이미지에 넣을 CA 인증서 묶음. 기본 경로는 `/etc/ssl/certs/ca-bundle.crt`이고, 다르면 `CA_BUNDLE`로 지정한다(Debian, Ubuntu는 `/etc/ssl/certs/ca-certificates.crt`).
- `terraform/cluster/example.tfvars`를 `terraform.tfvars`로 복사해 채운다. 이 파일과 state는 git에 올라가지 않는다.
- Docker는 이미지 빌드와 OpenSearch 비밀번호 해시에 쓴다.
- EIP 3개와 FIS service-linked role을 쓴다. FIS가 한 번에 회수할 수 있는 Spot 수의 기본 한도는 5대다. 한도를 먼저 확인한다.

## 실행

```bash
scripts/01-infra.sh            # Terraform. plan을 검사한 뒤 그 plan만 적용
scripts/00-image.sh            # 앱 이미지 빌드와 push. 매니페스트가 쓰는 태그를 모두 만든다. 태그는 덮어쓸 수 없으므로 다시 만들 때는 TAGS로 새 이름을 준다
scripts/02-tunnel.sh start     # 비공개 API endpoint로 가는 터널 (AZ a를 끊는 시험이면: start a)
scripts/03-platform.sh         # Karpenter, KEDA, kro, Istio, Argo Rollouts, Prometheus (GRAFANA=1이면 대시보드도)
FAULTS=1 RECORDER=1 scripts/04-fare.sh   # 예매 앱, 제어기, 부하 클라이언트. 두 변수는 시험할 때만 필요하다
scripts/07-search.sh up        # OpenSearch와 문서 200만 건. park는 노드를 0으로, wake는 다시 켠다
scripts/06-cost.sh loop &      # 5분마다 비용 추정 기록, 합계는 scripts/06-cost.sh total. 99-down.sh가 멈춘다
```

`01-infra.sh`를 다시 실행하면 Karpenter 큐의 지연이 Terraform의 기본값(0초)으로 돌아가려 하고, 계획 검사가 이 변경을 막는다. 큐의 `DelaySeconds`를 0으로 바꾼 뒤 실행하고, 끝나면 `scripts/04-fare.sh`로 60초를 다시 넣는다.

### 측정하기 전에

**공개된 결과를 먼저 옮긴다.** `measurements/fare`와 `measurements/search`에는 우리가 잰 결과가 들어 있다. 그대로 두면 새 결과가 같은 이름의 파일을 덮어쓰거나, `farebatch.py`가 이미 끝난 것으로 보고 건너뛰거나, 표에 두 결과가 섞인다.

```bash
mkdir -p measurements/published
mv measurements/fare measurements/search measurements/published/
mkdir -p measurements/fare measurements/search
```

새로 잰 결과만 집계한다. 한 달 99.95% 계산에는 비교, 회수, 단일 장애, 소문을 놓친 특가의 결과가 모두 있어야 하므로 일부만 돌려서는 판정할 수 없다. OpenSearch 시험은 `calibrate`를 먼저 해야 부하를 정하는 `load.json`이 생긴다.

**시험이 건드리는 대상을 확인한다.**

| 시험 | 대상 | 위험 |
|---|---|---|
| `reclaim`, `--fault three` | AZ마다 앱 Spot 노드 1대. 통지 2분 뒤 종료 | 앱 Pod가 다른 노드로 옮겨 간다 |
| `--fault terminate` | AZ마다 앱 노드 1대를 통지 없이 종료. **온디맨드 노드도 고른다** | 처리 중이던 요청이 끊긴다 |
| `--fault three+nocap` | 3대 회수와 함께 **Karpenter의 IAM 역할**에 용량 부족 오류를 5분 동안 주입 | 그동안 이 클러스터가 새 노드를 살 수 없다 |
| `--fault all`, `all-before` | 예매 앱의 Spot 노드 전부 | **같은 계정과 리전의 다른 클러스터까지 EC2 호출이 제한될 수 있다.** 격리된 계정에서만 한다. 계정 소유자가 승인했을 때만 `MASS_RECLAIM=approved`를 지정한다. 없으면 `fare.py`와 `farebatch.py` 모두 시작하지 않는다 |
| `search.py run --test all` | OpenSearch의 search 노드 3대 | 조회가 온디맨드로 몰린다 |

회수와 종료 시험은 회차마다 새 태그 값과 FIS 템플릿의 사본을 만들어 고른 노드만 대상으로 한다(`bench/strike.py`). 시작하기 직전에 태그가 붙은 인스턴스가 고른 것과 같은지 확인하고, 다르면 시작하지 않는다. 시작한 뒤에도 FIS가 실제로 잡은 대상을 고른 것과 비교해, 다르면 실험을 멈추고 그 회차를 무효로 한다. 다만 그때는 이미 통지가 나갔을 수 있다. 끝나거나 실패하면 태그와 사본을 지우고, 지우지 못한 것은 직접 실행할 명령과 함께 마지막에 다시 알린다. 강제로 종료했거나 이 알림이 나왔으면 남은 태그, 템플릿 사본, 실행 중인 FIS 실험을 확인한다. 태그가 남아 있으면 다음 시험은 멈춘다. 다른 시험이 돌고 있지 않은지 확인하고 `zonal-lab-fault` 태그를 뗀 뒤 다시 실행한다.

측정은 `lab_env`가 채우는 환경 변수를 쓴다.

```bash
bash                                                    # lib.sh가 set -e를 켜므로 측정용 셸을 따로 연다
source scripts/lib.sh; lab_env; set +e
python3 bench/fare.py reclaim --label C --long          # 평소 부하에서 AZ마다 Spot 노드 1대 회수
python3 bench/fare.py reclaim --label K --long          # 같은 시험을 제어기 없이, Karpenter 기본 동작으로
python3 bench/fare.py sale --arm 5                      # 소문을 듣고 조회 Pod 78개를 미리 띄운 특가(--arm 2는 45개)
python3 bench/fare.py sale --arm 2 --fault three        # 특가 중 3대 회수(공개된 결과에서는 열리고 약 75초 뒤 FIS 작업 시작)
python3 bench/farebatch.py kc --list                    # 정해 둔 목록에서 남은 것
python3 bench/search.py calibrate                       # search 노드 없이 On-Demand만으로 견디는 조회량
python3 bench/search.py run --test all                  # search 노드 전부 회수
python3 bench/farereport.py                             # 모은 결과의 표와 판정
```

`bench/fare.py`는 실행마다 클라이언트가 기록한 모든 예매를 DynamoDB와 대조하고, 유실·중복·초과 판매가 하나라도 있으면 종료 코드 3으로 끝난다. `bench/search.py`는 성공 응답을 받은 모든 문서를 ID로 다시 읽어 대조한다.

### 선택: 한 달 99.95%로 환산

`bench/fareslo.py`는 필요한 회차가 없으면 계산하지 못하고 오류로 끝난다. 3대 회수, AZ 단절, 새 노드를 살 수 없음, 소문이 맞은 특가와 놓친 특가를 **모두 모은 뒤에만** 실행한다.

```bash
python3 bench/fareslo.py 5     # 78개 구성. 45개 구성은 끝의 5를 뺀다
```

## 정리

**측정이나 집계가 실패했거나 중간에 멈췄어도 이 단계는 실행한다.** 새 셸에서 바로 실행해도 된다. 배포할 때와 같은 폴더, 같은 AWS 계정에서 실행하고, `WORK`를 바꿨다면 같은 값을 지정한다.

```bash
scripts/99-down.sh             # state에 있는 것을 지우고, 태그와 API로 남은 AWS 리소스가 없는지 확인
```

무엇을 지울지는 Terraform state로 정한다.

- state를 읽지 못하거나, 배포한 계정과 리전과 이름을 알 수 없거나, 현재 AWS 계정이 배포한 계정과 다르면 아무것도 지우지 않고 종료 코드 1로 끝난다.
- 클러스터 state와 IPv6 state가 모두 비어 있으면 **조회만 한다.** 다 지운 뒤 다시 실행해도 AWS와 Kubernetes의 삭제 명령은 나가지 않는다.
- 무엇을 배포했었는지는 첫 정리 때 `$WORK/down-*.env`에 적는다. 파일 이름에 폴더 경로와 state의 lineage가 들어가므로 여러 배포가 `WORK`를 함께 써도 섞이지 않는다. state가 비었는데 이 폴더의 기록이 정확히 하나가 아니면 조회할 대상을 알 수 없으므로 `cannot be confirmed`와 종료 코드 1로 끝난다. 폴더를 옮겼거나 복사했을 때, 이 방식 이전의 스크립트로 지웠을 때도 그렇다.
- state 밖의 삭제(Karpenter 노드, 강제 종료된 회차의 FIS 템플릿 사본)는 state에 EKS 클러스터가 있고, 같은 이름으로 지금 실행 중인 클러스터의 endpoint가 state와 같을 때만 한다. 클러스터를 만들기 전에 멈춘 배포는 state에 있는 것만 지운다. 태그가 같은 리소스가 남아 있으면 `LEFT`로 알리므로, 어느 배포의 것인지 확인하고 직접 지운다.
- IPv6는 `terraform/ipv6` state의 계정, 리전, VPC가 클러스터의 것과 같고 그 VPC의 다른 서브넷이 IPv6를 쓰지 않을 때만 지운다. 아니면 보류하고 종료 코드 1로 끝난다.
- `kubectl`은 `$WORK/kubeconfig`만 쓴다. 이 파일이 가리키는 클러스터가 state의 클러스터와 다르거나 API가 응답하지 않으면 Kubernetes 단계를 건너뛴다. 이때 남는 Karpenter 노드는 `Project` 태그, 클러스터 태그, VPC가 모두 맞는 것만 종료한다.
- `DELETING`처럼 지워지는 중인 리소스는 남은 것으로 보고 30초 간격으로 다시 확인한다.
- 태그 API는 지운 리소스와 지울 수 없는 기록(Karpenter의 fleet 요청, FIS 실험 이력)도 한동안 보여 준다. 그래서 종류별 조회가 있는 것은 그 결과를 따르고, 태그 API는 그 밖의 종류가 남았는지 볼 때만 쓴다.
- Terraform 삭제가 실패했거나, 보류한 것이 있거나, AWS 리소스가 남아 있으면 목록을 보여 주고 종료 코드 1로 끝난다. 원인을 고친 뒤 같은 명령을 다시 실행한다. state와 AWS 조회가 모두 비었을 때만 `nothing left`와 종료 코드 0이 나온다. 비용이 계속 나가므로 그때까지 확인한다.
- `kubectl` 삭제의 실패와 비용 기록을 멈추지 못한 것은 화면에만 나오고 종료 코드에 들어가지 않는다. 그 때문에 남은 AWS 리소스는 마지막 조회에서 드러난다.

여러 배포를 구분하는 위의 확인은 외부 명령을 모의로 바꾼 테스트(`bench/test_down.py`)로만 확인했다. 측정 환경은 그 확인을 넣기 전의 스크립트로 지웠다.

## 알아 둘 것

- **접속 터널.** EKS는 비공개 API endpoint의 네트워크 인터페이스를 예고 없이 바꾸기도 한다. `02-tunnel.sh`가 끊김을 감지해 새 주소로 다시 붙는다. 접속 호스트를 메모리 512 MB(t4g.nano)로 두었을 때 패키지 정보 갱신 중 메모리가 부족해 호스트가 멎은 적이 있어 t4g.small을 쓴다.
- **큐 지연 60초의 대가.** 제어기가 멈춰 있고 빈자리도 없으면 마지막 SIGTERM이 2분을 넘길 수 있다. 한 번 잰 값은 FIS 작업 시작 약 126초 뒤로 추정했다. 긴 요청이 많으면 줄인다. 제어기를 쓰지 않으면 `scripts/04-fare.sh 0`으로 없앤다.
- **공유 계정의 EC2 호출 한도.** 노드 수십 대를 한꺼번에 회수하면 같은 계정의 다른 클러스터까지 호출이 제한될 수 있다. 그래서 `bench/fare.py`와 `bench/farebatch.py`는 `MASS_RECLAIM=approved`가 없으면 예매 앱의 전부 회수를 시작하지 않는다. `farebatch.py`는 회차마다 CloudTrail을 확인해 다른 쪽이 제한됐으면 멈춘다(`bench/account.py`).
- **KEDA가 신호를 읽는 주기.** `ScaledObject`의 `pollingInterval: 5`는 여기서 읽는 주기를 바꾸지 않는다. KEDA 2.21은 `minReplicaCount`가 1 이상이고 `idleReplicaCount`, `useCachedMetrics`, `scalingModifiers`를 쓰지 않으면 HPA가 물을 때만 신호를 읽는다([문서](https://keda.sh/docs/2.21/reference/scaledobject-spec/#pollinginterval)). EKS의 HPA 주기는 15초다.
- **미리 띄울 개수.** 소문 단계별 최소 Pod 수는 `app-manifests/fare/rumour.yaml`의 `LEVEL_PODS`다. 기본값은 45개 구성이다. 78개로 쓰려면 조회의 세 번째 값을 26으로 바꾼다.
- **OpenSearch와 Pod Identity.** OpenSearch는 플러그인이 `config/` 밖의 파일을 읽지 못하게 막는다. 그래서 S3 플러그인이 쓸 토큰을 `config/aws`에 마운트한다.
- **OpenSearch의 용량 규칙.** search 노드를 모두 잃어도 On-Demand가 받을 수 있는 만큼만 조회를 받아야 한다. 그 한계는 `bench/search.py calibrate`로 잰다.
- **`search_replica.strict: false`는 예비용 설정이 아니다.** search replica가 없을 때만이 아니라 평소에도 조회가 primary와 write replica로 나뉜다. 조회를 온디맨드에서 떼어 놓으려면 `true`여야 하지만, 그러면 search replica가 없을 때 조회가 실패한다.
- **OpenSearch 접속은 On-Demand 노드의 Service로.** search 노드의 Service로 보내면 모두 회수됐을 때 받을 곳이 없다.

## 공유 VPC에서 지키는 것

- `scripts/check_plan.py`는 VPC 생성, 기존 리소스 변경·삭제, public LB, public IP, 전 세계에 열린 inbound가 plan에 있으면 적용을 거부한다.
- API endpoint는 비공개뿐이고 LB, Ingress, 노드 public IP가 없다. 접속 호스트의 보안 그룹에는 inbound 규칙이 없다.
- 새 서브넷에 `kubernetes.io/role/internal-elb` 태그를 달지 않는다. 같은 VPC의 다른 클러스터가 자기 LB를 이 서브넷에 만들 수 있다.
- FIS 대상은 새 서브넷의 ARN, 이 클러스터의 앱·search 노드, **Karpenter의 IAM 역할**이다. 용량 부족 시험은 이 역할이 EC2에 새 인스턴스를 요청할 때 오류를 돌려준다. 노드는 `Project` 태그와 시험 도구가 주입 직전에 붙인 태그로 고른다. 통지가 있는 회수는 Spot만, 통지 없는 종료(`terminate`)는 온디맨드도 대상이다. `scripts/fis_dryrun.py`는 회차와 상관없이 대상이 정해진 템플릿(AZ 단절, 용량 부족, 이전 구성의 회수)을 실행 없이 확인한다. 이전 구성을 배포하지 않았다면 `spot_reclaim` 세 줄은 대상이 없어 `failed`로 나오고 종료 코드도 1이다. 예매와 search 노드의 회수는 회차가 노드를 고르기 전에는 대상이 없으므로 이 도구로 확인할 수 없고, `bench/strike.py`가 시작 직전에 확인한다. 시험 중 다른 서브넷의 network ACL이 바뀌면 stop condition 알람을 울려 멈춘다.
- 네트워크 정책으로 `collector`만 인터넷에 나갈 수 있다. User-Agent에는 운영자 정보가 없고, 게시물 본문이나 작성자는 저장하지 않는다.

## AWS 서비스의 SLA

2026-12-23 UTC에 공식 페이지에서 확인했다. **AWS SLA는 지키지 못했을 때 요금 일부를 크레딧으로 돌려준다는 약속이고, 이 서비스의 가용성을 보장하지 않는다.** 아래 수치를 곱해도 우리 서비스의 가용성이 되지 않는다. Spot 회수나 새 인스턴스를 받지 못하는 용량 부족은 표의 어느 항목으로도 막을 수 없으므로 구성으로 견뎌야 한다.

| 서비스 | 월 가동률 약속 | 조건 | 페이지 갱신일 |
|---|---:|---|---|
| [EKS](https://aws.amazon.com/eks/sla/) | 99.95% | 표준 control plane의 Kubernetes endpoint, 5분 단위 | 2026-03-20 |
| EKS | 99.99% | provisioned control plane, 1분 단위 | 2026-03-20 |
| [EC2](https://aws.amazon.com/compute/sla/) | 99.99% | 두 개 이상 AZ에 나눠 실행한 리전 단위 | 2022-05-25 |
| EC2 | 99.5% | 인스턴스 하나 | 2022-05-25 |
| [Elastic Load Balancing](https://aws.amazon.com/elasticloadbalancing/sla/) | 99.99% | 두 개 이상 AZ. AZ 하나면 99.9%. 이 샘플은 LB를 만들지 않는다 | 2026-11-25 |
| [NAT Gateway](https://aws.amazon.com/vpc/sla/) | 99.9% | NAT gateway 하나. 페이지에 regional NAT gateway를 따로 적은 내용은 없다 | 2022-05-05 |
| [ECR](https://aws.amazon.com/ecr/sla/) | 99.9% | 리전 단위 | 2022-05-04 |
| [DynamoDB](https://aws.amazon.com/dynamodb/sla/) | 99.99% | 리전 단위, 표준 테이블. 예매 원장 | 2025-05-14 |
| [S3](https://aws.amazon.com/s3/sla/) | 99.9% | S3 Standard. OpenSearch 색인의 원본 | 2023-11-28 |
| [SQS](https://aws.amazon.com/messaging/sla/) | 99.9% | 리전 단위. Karpenter가 Spot 회수 통지를 받는 경로 | 2022-05-04 |

요청 경로에 있는 것은 EC2(와 앞에 둘 LB), 예매의 DynamoDB, 색인의 S3다. EKS control plane, NAT, ECR, SQS가 멈추면 떠 있는 Pod는 계속 응답하지만 새 Pod와 노드가 늦어진다.

## 이 폴더의 다른 구성

- **A·B 비교(`kro/webapp-rgd.yaml`, `scripts/04-app.sh`, `scripts/05-measure.sh`)**: On-Demand base와 Spot surge로 나눈 이전 구성이다. AZ 장애와 급증을 쟀고 결과는 [measurements/eks](measurements/eks)에 있다. canary는 `WebApp`의 `version`을 바꾸면 시작한다.
- **외부 신호(`collector`)**: Hacker News API와 Bluesky Jetstream만 실제로 연결한다. 둘 다 키가 없다. X와 Threads는 공식 응답 형식에 맞춘 **재생 데이터**이고 메트릭에 `mode="replay"`로 표시된다. 예매 앱의 소문도 재생 데이터(`bench/rumours.json`)다. 본문과 작성자는 저장하지 않는다.
- **앱 하나로 묶은 배포(`kro/fare-app-rgd.yaml`)와 IPv6(`terraform/ipv6`)**: EKS에서 재지 않았다.

## 로컬 시험

```bash
(cd app && go test ./...); (cd bench && python3 -m unittest)
python3 tests/local_ownership.py measurements/local/ownership.json   # kwok + kro + Argo Rollouts
python3 tests/local_booster.py app/app measurements/local/booster.json
```

## 라이선스

[MIT-0](LICENSE)
