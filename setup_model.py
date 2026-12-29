"""One-time download of the public GGUF. The application never fetches weights."""
from pathlib import Path
from hashlib import file_digest
from tempfile import NamedTemporaryFile
from shutil import copyfileobj
from urllib.request import urlopen

REVISION = "91cad51170dc346986eccefdc2dd33a9da36ead9"
WEIGHTS = Path(__file__).resolve().parent / "models" / "qwen2.5-1.5b-instruct-q4_k_m.gguf"
URL = f"https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/{REVISION}/{WEIGHTS.name}"
SHA256 = "6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e"


def verify(path):
    with path.open("rb") as src:
        if file_digest(src, "sha256").hexdigest() != SHA256:
            raise ValueError("Model checksum mismatch. Check the download before using it.")


def install():
    WEIGHTS.parent.mkdir(exist_ok=True)
    if WEIGHTS.exists():
        verify(WEIGHTS)
    else:
        with NamedTemporaryFile(dir=WEIGHTS.parent, delete=False) as stream:
            part = Path(stream.name)
            try:
                with urlopen(URL, timeout=300) as src:
                    copyfileobj(src, stream, 1024 * 1024)
                stream.close()
                verify(part)
                part.replace(WEIGHTS)
            finally:
                stream.close()
                part.unlink(missing_ok=True)
    print(f"Verified {WEIGHTS.name}  {SHA256}")


if __name__ == "__main__":
    install()
