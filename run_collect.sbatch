#!/bin/bash
#SBATCH --job-name=sportalpha-collect
#SBATCH --account=gts-sd111
#SBATCH -N 1
#SBATCH --cpus-per-task=2
#SBATCH --mem=4G
#SBATCH --time=2:00:00
#SBATCH -q inferno
#SBATCH -o logs/%j.out
#SBATCH -e logs/%j.err

# Submit from repo root:  mkdir -p logs && sbatch run_collect.sbatch
source .venv/bin/activate

python scripts/collect.py --config config/markets.yaml --quiet --minutes 119
