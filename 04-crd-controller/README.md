# 4편: 회수 정책 CRD와 제어기

Spot 회수를 어떻게 처리할지 `ReclaimPolicy`로 선언하고, 제어기가 **도중에 죽어도 남은 일을 이어받는지** 로컬 kind에서 재는 샘플이다. AWS 계정이 필요 없고 비용이 들지 않는다.

> 1편에서 이 종류의 제어기와 Karpenter 기본 처리는 미리 정한 기준으로 **차이가 없었다**. 이 샘플은 CRD와 controller의 원리를 보는 예이고, 회수에 제어기가 필요하다는 뜻이 아니다. 운영 환경에 그대로 쓰지 않는다.

| 파일 | 하는 일 |
|---|---|
| `api/v1alpha1/types.go` | API. 사람이 적는 `spec`, 제어기가 적는 `status`, 검증 규칙. 여기서 `config/crd.yaml`을 만든다 |
| `reclaim.go` | 본다 → 잃을 Pod를 `status`에 적는다 → 고친다 → 알린다 |
| `plan.go` | 임시 Pod 수, 지금 옮겨도 되는 수, PDB 값을 정하는 계산. 바깥을 부르지 않는다 |
| `notice.go` | SQS의 회수 통지를 노드의 annotation으로 옮긴다 |
| `reclaim_test.go` | 클러스터 없이 도는 시험. `go test ./...` |
| `config/` | CRD, 제어기와 권한, 정책 예 |
| `kind/run.py` | 회수를 절반 진행하고 제어기를 죽인 뒤 바깥에서 지켜본다 |
| `CRITERIA.md` | 재기 전에 정한 질문, 조건, 합격 기준과 그 뒤의 변경 기록 |

임시 Deployment에는 **Pod를 고르는 데 쓰는 라벨만** 복사한다. 처음에는 라벨을 모두 복사했고, 이 제어기를 kro가 만든 Deployment와 함께 쓰자 kro의 소속 라벨까지 따라가 kro가 임시 Deployment를 지웠다. EKS에서 다시 재니 이 결함이 회수 중 요청 실패의 원인이었다([5편의 재시험](../05-kro-app/README.md#회수-1회차의-실패는-왜-났나-재시험-2026-12-26)).

## 실행

Docker, Go 1.26, kubectl, Helm, [kind](https://kind.sigs.k8s.io/) 0.33, AWS CLI, Python 3이 필요하다. AWS CLI는 클러스터 안의 SQS 호환 서버(moto)에 메시지를 넣는 데만 쓴다. kubeconfig는 `kind/.work`에만 만들고 `~/.kube/config`는 건드리지 않는다.

```bash
cd kind
./up.sh                      # 클러스터, 앱, 부하, moto
./validate.sh                # 틀린 정책이 API 서버에서 거절되는지
python3 run.py P leader 1    # 한 회차
python3 run.py all           # 본 시험 31회. 결과 파일이 있는 회차는 건너뛴다
python3 run.py more          # 추가 시험 6회
python3 report.py            # 결과 표
./up.sh down
```

`kind`가 `too many open files`로 실패하면 호스트의 `fs.inotify.max_user_instances`가 모자란 것이다. 다른 kind 클러스터를 먼저 지우거나 한도를 올린다.

API를 고쳤으면 CRD를 다시 만든다.

```bash
controller-gen object crd paths=./api/... output:crd:stdout > config/crd.yaml   # controller-tools v0.23.0
```

