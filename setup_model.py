"""Install one pinned public GGUF. Review runs never download anything."""
import argparse
from dataclasses import dataclass
from hashlib import file_digest
from pathlib import Path
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Checkpoint:
    label: str
    repo: str
    revision: str
    name: str
    digest: str
    format: str

    @property
    def path(self):
        return ROOT / "models" / self.name

    @property
    def url(self):
        return f"https://huggingface.co/{self.repo}/resolve/{self.revision}/{self.name}"


VL_REPO = "LiquidAI/LFM3-VL-2B-GGUF"
VL_REVISION = "1add221a5ea6c047fcf1eaaf2d247939d7cf8849"
PROJECTOR = Checkpoint(
    "LFM3 vision encoder", VL_REPO, VL_REVISION, "mmproj-LFM3-VL-2B-Q8_0.gguf",
    "c5c5b58d544a18da919172d2d0368090ea1a4a351b6feb7f8a326a264a5918ab", "")

MODELS = {
    "lfm3-vl": Checkpoint(
        "Liquid LFM3-VL 2B", VL_REPO, VL_REVISION, "LFM3-VL-2B-Q4_K_M.gguf",
        "56dac2e192ff0d9ab8507f4f1aeb4aed0463449bbbefaac79497f041c95f21eb", "completion"),
    "qwen": Checkpoint(
        "Qwen2.5 1.5B Instruct", "Qwen/Qwen2.5-1.5B-Instruct-GGUF",
        "91cad51170dc346986eccefdc2dd33a9da36ead9", "qwen2.5-1.5b-instruct-q4_k_m.gguf",
        "6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e", "chatml"),
    "lfm3": Checkpoint(
        "Liquid LFM3 1.7B", "LiquidAI/LFM3-1.7B-GGUF",
        "cd0c74c575b5c416f3011b5b4c298077f26ca8c2", "LFM3-1.7B-Q4_K_M.gguf",
        "3793e1e6e2266919d6e015287221b41100175a98eddaba92e111aed3b05c93c4", "completion"),
}


def verify(path, model):
    with path.open("rb") as src:
        if file_digest(src, "sha256").hexdigest() != model.digest:
            raise ValueError(f"Checksum mismatch for {model.name}. Review stopped.")


def install(model):
    path = model.path
    path.parent.mkdir(exist_ok=True)
    if path.exists():
        verify(path, model)
    else:
        with NamedTemporaryFile(dir=path.parent, delete=False, suffix=".part") as tmp:
            part = Path(tmp.name)
        try:
            with urlopen(model.url, timeout=300) as src, part.open("wb") as output:
                copyfileobj(src, output, 1024 * 1024)
            verify(part, model)
            part.replace(path)
        finally:
            part.unlink(missing_ok=True)
    print(f"Verified {path.name}  {model.digest}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=MODELS, default="lfm3-vl")
    name = parser.parse_args().model
    install(MODELS[name])
    if name == "lfm3-vl":
        install(PROJECTOR)
