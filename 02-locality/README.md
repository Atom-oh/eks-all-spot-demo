# 02-locality: 같은 AZ 라우팅과 네트워크 비용

[블로그 2편](https://blog.atomai.click/eks-locality-network-cost/)의 코드와 결과입니다. 질문과 합격 기준, 측정 중에 바꾼 것은 [CRITERIA.md](CRITERIA.md)에 있습니다.

1편의 클러스터(저장소 루트의 `scripts/`) 위에 앱 하나와 VPC flow log만 더합니다. 앱은 sidecar가 있는 `mesh`와 없는 `plain` 네임스페이스에 똑같이 뜹니다.

| 파일 | 하는 일 |
|---|---|
| `app/` | 서버(`serve`)와 일정한 간격으로 보내는 클라이언트(`load`). 바이너리 하나 |
| `terraform/` | 노드 서브넷 3개의 flow log와 버킷. 클러스터와 따로 만들고 먼저 지움 |
| `manifests/`, `deploy.sh` | 배포와 제거 |
| `measure.py` | 고른 부하, 한 AZ에 몰린 부하, istiod 재시작 |
| `nat.py` | S3 gateway endpoint가 있을 때와 없을 때 NAT를 지난 바이트 |
| `inflight.py` | Pod마다 처리 중인 요청 수를 Prometheus에서 읽어 `results/*.json`에 더함. 클러스터를 지우기 전에 실행 |
| `flow.py` | flow log를 AZ별로 합쳐 `results/*.json`에 더함 |
| `results/` | 회차별 결과. 주소는 넣지 않음 |

## 실행

```bash
# 저장소 루트에서. lab.env 등 준비는 루트 README를 따릅니다
scripts/01-infra.sh && scripts/02-tunnel.sh start && scripts/03-platform.sh
02-locality/deploy.sh up

source scripts/lib.sh; lab_env; set +e
mv 02-locality/results 02-locality/results.published   # 결과가 있는 회차는 건너뛰므로 옮겨 둔다
python3 02-locality/measure.py batch even     # 약 32분
python3 02-locality/measure.py batch skew     # 약 48분
python3 02-locality/measure.py istiod         # 35분
python3 02-locality/nat.py images; python3 02-locality/nat.py run; python3 02-locality/nat.py read
python3 02-locality/inflight.py               # 클러스터를 지우기 전에
python3 02-locality/flow.py                   # 마지막 회차 10분 뒤

02-locality/deploy.sh down                    # 반드시 클러스터보다 먼저
scripts/99-down.sh
```

- `istioctl`이 이미 PATH에 있으면 `03-platform.sh`가 그 버전으로 설치합니다. 결과는 Istio 1.32.2에서 쟀으므로 버전을 확인하세요.
- `nat.py run`은 이 클러스터가 만든 route table에서 S3 gateway endpoint를 뗐다가 다시 붙입니다. 다른 워크로드가 함께 쓰는 route table에서는 실행하지 마세요. 강제로 종료(`kill -9`)하면 되돌리지 못합니다.
- 부하 조절 주소(`/rate`)는 네임스페이스의 `control` Secret에 든 키가 있어야 받습니다.

## 결과를 읽을 때

- 클라이언트는 놀고 있는 연결을 호스트당 4,000개까지 유지한다(`app/main.go`의 `MaxIdleConnsPerHost`, Go 기본값은 2). `plain` 경로에서 한 Pod에 요청이 몰리는 정도는 이 값에 달려 있을 수 있다.
- `even-off-3`과 `even-off-4`의 `plain` 바이트는 검산 기준(100~120%)에 못 미쳐 판정에 쓰지 않았다.
- `inflight_per_pod`는 `even-on-1`, `even-on-2`, `even-on-3`, `even-off-2`에만 있다. p99가 튄 회차를 조사하려고 이 4회만 읽었고, 나머지는 클러스터를 지운 뒤라 채우지 못했다. `inflight.py`는 그때 쓴 명령을 나중에 정리한 것이라 파일째 실행해 보지는 않았다.
- 비용은 2.5시간에 약 $4로 추정한다(2026-12-25). 2.46시간 동안 쓴 자원의 요금 합계 $2.84(`scripts/06-cost.sh`)에 AZ 간 통신, NAT 처리, 로그를 약 $1로 어림해 더한 값이다. 청구서로 확인하지 않았다.
