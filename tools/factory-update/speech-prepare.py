"""Factory speech models: check required files without locking their contents to hashes."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def catalog(model_id=None):
    data = json.loads((ROOT / 'catalog.json').read_text(encoding='utf-8'))
    model_id = model_id or data['default']
    return model_id, data['models'][model_id]


def verify(model_dir, model_id, spec):
    names = [spec[key] for key in ('encoder', 'decoder', 'joiner', 'tokens', 'lexicon')]
    for name in [*names, 'keywords.txt', 'keywords_raw.txt']:
        path = model_dir / name
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f'Missing or empty factory speech model file: {path}')
    return {'model_id': model_id}


if __name__ == '__main__':
    model_id, spec = catalog()
    verify(ROOT / 'models' / model_id, model_id, spec)
    print('Factory model files present. Replace model files directly; no checksum is required.')
