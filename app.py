"""
Component 1 Inference Service

Loads the fine-tuned multi-task RoBERTa-Large checkpoint once at startup and
exposes a POST endpoint that takes raw bug report text and returns, per
sentence: which structural labels fired (OB / EB / S2R), a HIGH/LOW quality
label (for structural sentences only), and an overall "complete" flag.
"""

import os
import re

import torch
import torch.nn as nn
from fastapi import FastAPI
from pydantic import BaseModel
from transformers import RobertaConfig, RobertaModel, AutoTokenizer

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# Which checkpoint to serve. v12b is the default (best test macro-F1, 0.780).
# Set COMPONENT1_MODEL=v10 to roll back to the previous model.
# Thresholds were tuned on the validation split for each checkpoint and do not
# carry over between checkpoints.
# Note: quality_head outputs P(LOW), not P(HIGH) - see classify_sentences() below.
MODELS = {
    # v10: one sentence per input. Test macro-F1 0.747 (OB 0.810, EB 0.729, S2R 0.701).
    # SHA-256 171562925ab687a875d892a38f4c91ada25569e39fc6a27609cfb69b221842e5
    "v10": {
        "checkpoint": "./checkpoints/component1_v10.pt",
        "use_context": False,
        "thresholds": {"OB": 0.40, "EB": 0.55, "S2R": 0.85, "QUALITY": 0.70},
    },
    # v12b: each sentence is paired with the sentence before it in the same report,
    # as <s> sentence </s></s> previous sentence </s>. Test macro-F1 0.780
    # (OB 0.827, EB 0.783, S2R 0.732), quality F1 0.849.
    # SHA-256 76e4d1f94a5c894634a0443186caa5d827d483497d1b7d0427791f5628e90459
    "v12b": {
        "checkpoint": "./checkpoints/component1_v12b.pt",
        "use_context": True,
        "thresholds": {"OB": 0.35, "EB": 0.55, "S2R": 0.80, "QUALITY": 0.75},
    },
}

MODEL_VERSION = os.environ.get("COMPONENT1_MODEL", "v12b")
if MODEL_VERSION not in MODELS:
    raise ValueError(f"COMPONENT1_MODEL must be one of {sorted(MODELS)}, got {MODEL_VERSION!r}")
CHECKPOINT_PATH = os.environ.get("COMPONENT1_CHECKPOINT_PATH", MODELS[MODEL_VERSION]["checkpoint"])
USE_CONTEXT = MODELS[MODEL_VERSION]["use_context"]
THRESHOLDS = MODELS[MODEL_VERSION]["thresholds"]
MAX_LENGTH = 128  # tokens per input, same as training
BATCH_SIZE = 16

STRUCT_LABELS = ["OB", "EB", "S2R"]  # order matches struct_head's 3 output logits

DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")


# ---------------------------------------------------------------------------
# Model definition (must match the saved checkpoint's architecture exactly)
# ---------------------------------------------------------------------------

class BugReportModel(nn.Module):
    def __init__(self, dropout=0.3):
        super().__init__()
        config = RobertaConfig.from_pretrained("roberta-large")
        self.encoder = RobertaModel(config)

        self.struct_head = nn.Sequential(
            nn.Linear(1024, 256),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(256, 3),
        )
        self.quality_head = nn.Sequential(
            nn.Linear(1024, 256),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(256, 1),
        )

    def forward(self, input_ids, attention_mask):
        outputs = self.encoder(input_ids=input_ids, attention_mask=attention_mask)
        pooled = outputs.last_hidden_state[:, 0, :]  # raw <s> token hidden state, no pooler transform
        struct_logits = self.struct_head(pooled)
        quality_logits = self.quality_head(pooled)
        return struct_logits, quality_logits


# ---------------------------------------------------------------------------
# Sentence splitting
# ---------------------------------------------------------------------------
# Regex-based splitter: splits on '.', '!', '?' followed by whitespace and a
# capital letter or end of string. No external tokenizer dependency required.

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")


def split_into_sentences(text: str) -> list[str]:
    text = text.strip()
    if not text:
        return []
    raw_sentences = _SENTENCE_SPLIT_RE.split(text)
    return [s.strip() for s in raw_sentences if s.strip()]


# One report field (as typed in the app) -> sentences. Each line is split on its
# own and list markers such as "1." or "-" are removed, so typed steps are not
# glued together or split into stray "1." fragments.
_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*\u2022]|\(?\d+[.)]|step\s*\d+[:.)]?)\s+", re.IGNORECASE)


def split_field(text: str) -> list[str]:
    sentences = []
    for line in str(text).splitlines():
        line = _LIST_MARKER_RE.sub("", line).strip()
        if line:
            sentences.extend(split_into_sentences(line))
    return sentences


# ---------------------------------------------------------------------------
# Load model + tokenizer once at startup
# ---------------------------------------------------------------------------

print(f"Using device: {DEVICE}")
print(f"Component 1 model: {MODEL_VERSION} ({CHECKPOINT_PATH})")
print("Loading tokenizer...")
tokenizer = AutoTokenizer.from_pretrained("roberta-large")

print("Loading checkpoint...")
state_dict = torch.load(CHECKPOINT_PATH, map_location="cpu")

print("Building model and loading weights...")
model = BugReportModel()
model.load_state_dict(state_dict)
model.to(DEVICE)
model.eval()  # disables dropout; required for consistent inference
print("Model ready.")


# ---------------------------------------------------------------------------
# Inference helpers
# ---------------------------------------------------------------------------

def encode_with_context(sentence: str, previous: str) -> tuple[list[int], list[int]]:
    """Build <s> sentence </s></s> previous </s>, padded to MAX_LENGTH.

    Matches the v12b training notebook exactly: the sentence is kept whole
    (up to 124 tokens) and only the END of the previous sentence is kept, to
    fill the room that is left. The first sentence gets an empty context.
    """
    budget = MAX_LENGTH - 4
    t = tokenizer(sentence, add_special_tokens=False)["input_ids"][:budget]
    room = budget - len(t)
    c = tokenizer(previous, add_special_tokens=False)["input_ids"][-room:] if room > 0 and previous else []
    ids = [tokenizer.cls_token_id] + t + [tokenizer.sep_token_id, tokenizer.sep_token_id] + c + [tokenizer.sep_token_id]
    pad = MAX_LENGTH - len(ids)
    return ids + [tokenizer.pad_token_id] * pad, [1] * len(ids) + [0] * pad


def encode_batch(sentences: list[str], previous: list[str]) -> tuple[torch.Tensor, torch.Tensor]:
    if USE_CONTEXT:
        pairs = [encode_with_context(s, p) for s, p in zip(sentences, previous)]
        input_ids = torch.tensor([ids for ids, _ in pairs], dtype=torch.long)
        attention_mask = torch.tensor([mask for _, mask in pairs], dtype=torch.long)
        return input_ids, attention_mask
    encoded = tokenizer(
        sentences,
        truncation=True,
        max_length=MAX_LENGTH,
        padding="max_length",
        return_tensors="pt",
    )
    return encoded["input_ids"], encoded["attention_mask"]


def to_result(sentence: str, struct_probs: list[float], quality_prob_low: float) -> dict:
    fired_labels = [
        label
        for label, prob in zip(STRUCT_LABELS, struct_probs)
        if prob >= THRESHOLDS[label]
    ]

    is_structural = len(fired_labels) > 0
    quality_label = None
    if is_structural:
        quality_label = "LOW" if quality_prob_low >= THRESHOLDS["QUALITY"] else "HIGH"

    return {
        "text": sentence,
        "labels": fired_labels if fired_labels else None,
        "quality": quality_label,
        "probabilities": {
            "OB": round(struct_probs[0], 4),
            "EB": round(struct_probs[1], 4),
            "S2R": round(struct_probs[2], 4),
            "quality_low": round(quality_prob_low, 4),
        },
    }


@torch.no_grad()  # disables gradient tracking; inference-only, saves memory/time
def classify_sentences(sentences: list[str]) -> list[dict]:
    """Classify the sentences of one report, in reading order."""
    previous = [""] + sentences[:-1]  # context for v12b: the sentence before, in the same report
    results = []
    for i in range(0, len(sentences), BATCH_SIZE):
        chunk = sentences[i:i + BATCH_SIZE]
        input_ids, attention_mask = encode_batch(chunk, previous[i:i + BATCH_SIZE])
        struct_logits, quality_logits = model(
            input_ids=input_ids.to(DEVICE), attention_mask=attention_mask.to(DEVICE)
        )
        struct_probs = torch.sigmoid(struct_logits).cpu().tolist()            # [[p_OB, p_EB, p_S2R], ...]
        quality_low = torch.sigmoid(quality_logits).squeeze(-1).cpu().tolist()  # P(LOW) - training encoded LOW=1
        results.extend(to_result(s, sp, q) for s, sp, q in zip(chunk, struct_probs, quality_low))
    return results


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(title="Component 1 Inference Service")


class ReportRequest(BaseModel):
    text: str


class SentenceResult(BaseModel):
    text: str
    field: str | None = None
    labels: list[str] | None
    quality: str | None
    probabilities: dict


class ReportResponse(BaseModel):
    sentences: list[SentenceResult]
    complete: bool


@app.post("/classify", response_model=ReportResponse)
def classify_report(request: ReportRequest):
    sentences = split_into_sentences(request.text)
    results = classify_sentences(sentences)

    has_ob = any(r["labels"] and "OB" in r["labels"] for r in results)
    has_eb = any(r["labels"] and "EB" in r["labels"] for r in results)
    has_s2r = any(r["labels"] and "S2R" in r["labels"] for r in results)
    complete = has_ob and has_eb and has_s2r

    return {"sentences": results, "complete": complete}


class FieldsRequest(BaseModel):
    observed_behavior: str
    expected_behavior: str
    steps_to_reproduce: str


class FieldsResponse(BaseModel):
    sentences: list[SentenceResult]
    fields: dict
    missing: list[str]
    complete: bool


FIELD_LABELS = [("observed_behavior", "OB"), ("expected_behavior", "EB"), ("steps_to_reproduce", "S2R")]


@app.post("/classify_fields", response_model=FieldsResponse)
def classify_fields(request: FieldsRequest):
    """Field-aware structure check for the app's three boxes.

    Each box is split on its own and the sentences are classified in report
    order (so v12b still sees the previous sentence). A box passes when at least
    one of its own sentences gets that box's label (OB in Observed Behaviour,
    and so on). On 82 complete held-out test reports this wrongly rejected 27%
    instead of 50% with /classify on the joined text, and accepted wrong-type
    text in a box 13% of the time instead of 38%.
    """
    parts = [(key, label, split_field(getattr(request, key))) for key, label in FIELD_LABELS]
    results = classify_sentences([s for _, _, ss in parts for s in ss])
    fields, i = {}, 0
    for key, label, ss in parts:
        mine = results[i:i + len(ss)]
        i += len(ss)
        for r in mine:
            r["field"] = label
        fields[label] = {
            "found": any(label in (r["labels"] or []) for r in mine),
            "best_probability": max((r["probabilities"][label] for r in mine), default=0.0),
            "sentences": len(ss),
        }
    missing = [label for _, label in FIELD_LABELS if not fields[label]["found"]]
    return {"sentences": results, "fields": fields, "missing": missing, "complete": not missing}


@app.get("/health")
def health():
    return {"status": "ok", "device": str(DEVICE), "model": MODEL_VERSION}