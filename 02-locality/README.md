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
| `flow.py` | flow log를 AZ별로 합쳐 `results/*.json`에 더함 |
| `results/` | 회차별 결과. 주소는 넣지 않음 |

## 실행

```bash
# 저장소 루트에서. lab.env 등 준비는 루트 README를 따릅니다
scripts/01-infra.sh && scripts/02-tunnel.sh start && scripts/03-platform.sh
02-locality/deploy.sh up

source scripts/lib.sh; lab_env; set +e
python3 02-locality/measure.py batch even     # 약 32분
python3 02-locality/measure.py batch skew     # 약 48분
python3 02-locality/measure.py istiod         # 35분
python3 02-locality/nat.py images; python3 02-locality/nat.py run; python3 02-locality/nat.py read
python3 02-locality/flow.py                   # 마지막 회차 10분 뒤

02-locality/deploy.sh down                    # 반드시 클러스터보다 먼저
scripts/99-down.sh
```

- `istioctl`이 이미 PATH에 있으면 `03-platform.sh`가 그 버전으로 설치합니다. 결과는 Istio 1.32.2에서 쟀으므로 버전을 확인하세요.
- `nat.py run`은 이 클러스터가 만든 route table에서 S3 gateway endpoint를 뗐다가 다시 붙입니다. 다른 워크로드가 함께 쓰는 route table에서는 실행하지 마세요. 강제로 종료(`kill -9`)하면 되돌리지 못합니다.
- 부하 조절 주소(`/rate`)는 네임스페이스의 `control` Secret에 든 키가 있어야 받습니다.
