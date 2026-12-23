"""Start the local Ethereum investigation workbench."""
import argparse
import os
from pathlib import Path
import sys


def main():
    parser = argparse.ArgumentParser(description='链境智安 · 以太坊离线研判')
    parser.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    os.chdir(root)
    sys.dont_write_bytecode = True
    temp = root / 'artifacts/ethereum_offline/tmp'
    temp.mkdir(parents=True, exist_ok=True)
    os.environ.update(TMPDIR=str(temp), MPLCONFIGDIR=str(temp / 'mpl'),
                      PYTHONDONTWRITEBYTECODE='1')
    from src.ethereum_offline.bootstrap import ensure_builtin
    ensure_builtin()
    import uvicorn
    print(f'链境智安 http://127.0.0.1:{args.port}/   分析工作台 http://127.0.0.1:{args.port}/workspace', flush=True)
    uvicorn.run('api.main:app', host='127.0.0.1', port=args.port, workers=1)


if __name__ == '__main__':
    main()
