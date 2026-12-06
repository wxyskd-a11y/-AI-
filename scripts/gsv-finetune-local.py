#!/usr/bin/env python3
"""Run the installed GPT-SoVITS v2 dataset preparation and fine-tuning on CPU."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

import yaml


def train(vendor: Path, source: Path, output: Path, epochs: int, threads: int) -> None:
    tools = vendor / "GPT_SoVITS"
    configs = tools / "configs"
    pretrained = tools / "pretrained_models"
    v2 = pretrained / "gsv-v2final-pretrained"
    gpt_base = v2 / "s1bert25hz-5kh-longer-epoch=12-step=369668.ckpt"
    g_path, d_path = v2 / "s2G2333k.pth", v2 / "s2D2333k.pth"
    plan = json.loads(source.read_text(encoding="utf-8-sig"))
    if not plan:
        raise ValueError("Empty voice training manifest")
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(map(str, (vendor, tools))),
        "OMP_NUM_THREADS": str(threads),
        "MKL_NUM_THREADS": str(threads),
        "PYTHONUNBUFFERED": "1",
        "PYTHONIOENCODING": "utf-8",
        "TERM": "dumb",
        "version": "v2",
        "hz": "25hz",
        "i_part": "0",
        "all_parts": "1",
        "is_half": "False",
        "bert_pretrained_dir": str(pretrained / "chinese-roberta-wwm-ext-large"),
        "cnhubert_base_dir": str(pretrained / "chinese-hubert-base"),
        "pretrained_s2G": str(g_path),
        "s2config_path": str(configs / "s2.json"),
    }

    profiles = {}
    for role, profile in plan.items():
        if not role.isascii() or not role.replace("_", "").isalnum():
            raise ValueError(f"Invalid voice key: {role}")
        experiment = output / role
        experiment.mkdir(parents=True, exist_ok=True)
        weights = experiment / "weights"
        weights.mkdir(exist_ok=True)
        marker = experiment / "profile.json"
        if marker.is_file():
            candidate = json.loads(marker.read_text(encoding="utf-8"))
            if all(
                Path(candidate[key]).is_file()
                for key in ("gpt_weights", "sovits_weights")
            ):
                profiles[role] = candidate
                continue
        listing = Path(profile["training_list"]).resolve(strict=True)
        training_env = {
            **env,
            "exp_name": role,
            "opt_dir": str(experiment),
            "inp_text": str(listing),
            "inp_wav_dir": str(listing.parent),
        }

        def run(label: str, args: list[str]) -> None:
            print(f"{role}: {label}", flush=True)
            log = experiment / f"{label}.log"
            with log.open("w", encoding="utf-8") as file:
                result = subprocess.run(
                    [sys.executable, *args],
                    cwd=vendor,
                    env=training_env,
                    stdout=file,
                    stderr=subprocess.STDOUT,
                )
            if result.returncode:
                raise RuntimeError(f"{role}: {label} exit {result.returncode}; {log}")

        def preparation(script: str, part: str, result: str, header: str = "") -> None:
            dest = experiment / result
            if not dest.exists():
                run(script, [str(tools / "prepare_datasets" / f"{script}.py")])
                body = (experiment / part).read_text(encoding="utf-8")
                if not body.strip():
                    raise RuntimeError(f"Empty training features: {role}/{script}")
                dest.write_text(header + body, encoding="utf-8")

        preparation("1-get-text", "2-name2text-0.txt", "2-name2text.txt")
        if len(list((experiment / "4-cnhubert").glob("*.pt"))) != int(profile["clips"]):
            run(
                "2-get-hubert-wav32k",
                [str(tools / "prepare_datasets" / "2-get-hubert-wav32k.py")],
            )
        if len(list((experiment / "4-cnhubert").glob("*.pt"))) != int(profile["clips"]):
            raise RuntimeError(f"Incomplete HuBERT features: {role}")
        preparation(
            "3-get-semantic",
            "6-name2semantic-0.tsv",
            "6-name2semantic.tsv",
            "item_name\tsemantic_audio\n",
        )
        count = int(profile["clips"])
        if (
            len(
                (experiment / "2-name2text.txt")
                .read_text(encoding="utf-8")
                .splitlines()
            )
            != count
        ):
            raise RuntimeError(f"Incomplete phonemes: {role}")
        if (
            len(
                (experiment / "6-name2semantic.tsv")
                .read_text(encoding="utf-8")
                .splitlines()
            )
            != count + 1
        ):
            raise RuntimeError(f"Incomplete semantics: {role}")

        (experiment / "logs_s2_v2").mkdir(exist_ok=True)
        s2 = json.loads((configs / "s2.json").read_text(encoding="utf-8"))
        s2["train"].update(
            fp16_run=False,
            batch_size=1,
            epochs=epochs,
            pretrained_s2G=str(g_path),
            pretrained_s2D=str(d_path),
            if_save_latest=True,
            if_save_every_weights=True,
            save_every_epoch=1,
            gpu_numbers="",
            grad_ckpt=False,
            log_interval=1,
        )
        s2["model"]["version"] = "v2"
        s2["data"]["exp_dir"] = str(experiment)
        s2.update(
            s2_ckpt_dir=str(experiment),
            save_weight_dir=str(weights),
            name=role,
            version="v2",
        )
        s2_file = experiment / "s2.json"
        s2_file.write_text(json.dumps(s2), encoding="utf-8")
        cpu_stage = Path(__file__).with_name("gsv_cpu_stage.py")
        if not list(weights.glob("*.pth")):
            run("SoVITS", [str(cpu_stage), "sovits", str(s2_file)])
        s1 = yaml.safe_load((configs / "s1longer-v2.yaml").read_text(encoding="utf-8"))
        s1["train"].update(
            precision="32",
            batch_size=1,
            epochs=epochs,
            save_every_n_epoch=1,
            if_save_every_weights=True,
            if_save_latest=True,
            if_dpo=False,
            half_weights_save_dir=str(weights),
            exp_name=role,
        )
        s1["data"]["num_workers"] = 0
        s1.update(
            pretrained_s1=str(gpt_base),
            train_semantic_path=str(experiment / "6-name2semantic.tsv"),
            train_phoneme_path=str(experiment / "2-name2text.txt"),
            output_dir=str(experiment / "logs_s1_v2"),
        )
        s1_file = experiment / "s1.yaml"
        s1_file.write_text(yaml.safe_dump(s1), encoding="utf-8")
        if not list(weights.glob("*.ckpt")):
            run("GPT", [str(cpu_stage), "gpt", str(s1_file)])
        resolved = dict(profile)
        for key, suffix in (("gpt_weights", "ckpt"), ("sovits_weights", "pth")):
            files = [
                path
                for path in weights.glob(f"*.{suffix}")
                if path.stat().st_size > 1_000_000
            ]
            if not files:
                raise RuntimeError(f"GPT-SoVITS did not export {role}/{key}")
            resolved[key] = str(max(files, key=lambda path: path.stat().st_mtime))
        resolved["fine_tune_epochs"] = epochs
        marker.write_text(
            json.dumps(resolved, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        profiles[role] = resolved
        print(f"{role}: exported GPT and SoVITS", flush=True)
    (output / "gptsovits_voices.json").write_text(
        json.dumps(profiles, ensure_ascii=False, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installation", type=Path)
    parser.add_argument(
        "dataset",
        type=Path,
        help="Voice manifest with local .list files and held-out reference WAVs",
    )
    parser.add_argument("output", type=Path)
    parser.add_argument("--epochs", type=int, default=1)
    parser.add_argument("--threads", type=int, default=4)
    args = parser.parse_args()
    if min(args.epochs, args.threads) < 1:
        parser.error("epochs and threads must be positive")
    train(
        args.installation.resolve(),
        args.dataset.resolve(),
        args.output.resolve(),
        args.epochs,
        args.threads,
    )
