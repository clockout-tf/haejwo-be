"""STT 의존성·모델 별칭을 확인하고 선택적으로 고정 모델을 미리 로드한다."""

from argparse import ArgumentParser
from importlib import import_module


def main() -> None:
    parser = ArgumentParser()
    parser.add_argument("--dependencies-only", action="store_true")
    parser.add_argument("--load-model", action="store_true")
    arguments = parser.parse_args()

    for name in ("faster_whisper", "ctranslate2", "av"):
        try:
            import_module(name)
        except ImportError, OSError:
            raise SystemExit(f"STT runtime dependency unavailable: {name}") from None

    from faster_whisper.utils import available_models

    from app.core.config import Config

    config = Config()
    model = config.stt_model
    if model not in available_models():
        raise SystemExit("Configured STT model is not a supported faster-whisper alias")
    print(f"STT dependencies and configured model alias available: {model}")

    if arguments.load_model:
        from faster_whisper import WhisperModel

        WhisperModel(
            model,
            device=config.stt_device,
            compute_type=config.stt_compute_type,
            revision=config.stt_model_revision,
        )
        print("Pinned STT model weights are cached and loadable")


if __name__ == "__main__":
    main()
