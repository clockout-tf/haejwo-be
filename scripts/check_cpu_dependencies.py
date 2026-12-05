"""CPU 이미지에 CUDA 배포 패키지가 들어왔는지 확인한다. GPU 실행 검사는 아니다."""

from importlib.metadata import distributions


def main() -> None:
    names = {
        dist.metadata["Name"].lower().replace("_", "-")
        for dist in distributions()
        if dist.metadata["Name"]
    }
    blocked = sorted(
        name
        for name in names
        if name.startswith(("nvidia-", "cuda-", "cupy-cuda"))
        or name == "triton"
    )
    if blocked:
        raise SystemExit("CPU 이미지에 GPU 의존성 발견: " + ", ".join(blocked))
    print("CUDA 배포 패키지 없음: CPU 이미지 의존성 검사 통과")


if __name__ == "__main__":
    main()
