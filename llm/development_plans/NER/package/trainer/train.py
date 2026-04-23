from pathlib import Path
from typing import Dict, Tuple, List
from utils.gcp_storage import GCPStorage
import os
from transformers import (
    AutoTokenizer,
    AutoModelForTokenClassification,
    DataCollatorForTokenClassification,
)
from config.labels import NER_LABELS, BASE_ENTITY_TYPES
from datasets import Dataset
import json
import torch
from torch.utils.data import DataLoader
from torch.optim import AdamW
from tqdm.auto import tqdm
import wandb
from datetime import datetime
from seqeval.metrics import (
    precision_score as seq_precision_score,
    recall_score as seq_recall_score,
    f1_score as seq_f1_score,
    classification_report as seq_classification_report,
)


class Trainer:
    NULL_LABEL = "O"

    def __init__(
        self, device=None, model_name: str = "nlpaueb/legal-bert-base-uncased"
    ):
        self.model_name = model_name
        # Build consistent label mappings:
        # - BIO labels from config.NER_LABELS
        # - Add "O" (outside) label as the last class
        self.label_to_id = {v: i for i, v in enumerate(NER_LABELS)}
        # Add NULL / outside label
        self.label_to_id[self.NULL_LABEL] = len(self.label_to_id)
        # Mirror mapping for convenience (used in stratification, debugging, etc.)
        self.id_to_label = {i: v for v, i in self.label_to_id.items()}

        self.tokenizer = AutoTokenizer.from_pretrained(self.model_name)
        self.model = AutoModelForTokenClassification.from_pretrained(
            self.model_name, 
            num_labels=len(self.label_to_id),
            id2label=self.id_to_label,
            label2id=self.label_to_id
        )
        # Respect the input device if provided, else select 'mps' (Mac), then 'cuda', then cpu
        if device is not None:
            self.device = torch.device(device)
        elif torch.backends.mps.is_available():
            print("Using MPS device")
            self.device = torch.device("mps")
        elif torch.cuda.is_available():
            print("Using CUDA device")
            self.device = torch.device("cuda")
        else:
            print("Using CPU device")
            self.device = torch.device("cpu")
        self.model.to(self.device)
        self.gcp_project = os.environ.get("GCP_PROJECT")
        if not self.gcp_project:
            raise ValueError("GCP_PROJECT environment variable not set")
        self.bucket_name = os.environ.get("GCS_BUCKET_NAME")
        if not self.bucket_name:
            raise ValueError("GCS_BUCKET_NAME environment variable not set")
        self.gcp_storage = GCPStorage(gcp_project=self.gcp_project, bucket_name=self.bucket_name)
        # Validate WANDB_API_KEY is set (wandb.init() will use it automatically)
        if not os.environ.get("WANDB_API_KEY"):
            raise ValueError("WANDB_API_KEY environment variable not set")
    
    @classmethod
    def label_studio_annotation_gcs_storage_path(cls) -> str:
        """
        Return the label studio annotation GCS storage path.
        """
        return "development_plans/ner_training_data/"
    
    def _transform_ls_entry(self, json_data):
        """Normalize a Label Studio JSON object into a list of entries in the
        format `import_label_studio_data_from_json_data` expects."""
        entries = []
        if isinstance(json_data, dict) and "task" in json_data and "result" in json_data:
            entries.append({
                "data": json_data["task"]["data"],
                "annotations": [{"result": json_data["result"]}]
            })
        elif isinstance(json_data, list):
            for item in json_data:
                if isinstance(item, dict) and "task" in item and "result" in item:
                    entries.append({
                        "data": item["task"]["data"],
                        "annotations": [{"result": item["result"]}]
                    })
                else:
                    entries.append(item)
        else:
            entries.append(json_data)
        return entries

    def _download_gcs_annotations_by_file(self):
        """Download every annotation file and return a dict {gcs_blob_name: [entries]}."""
        print("📥 Downloading annotation files from GCS...")
        files = self.gcp_storage.list_files(self.label_studio_annotation_gcs_storage_path())
        files = [f for f in files if not f.endswith("/")]
        if not files:
            raise ValueError(f"No files found in GCS path: {self.label_studio_annotation_gcs_storage_path()}")

        per_file = {}
        for file in tqdm(files, desc="Downloading GCS annotations"):
            blob = self.gcp_storage.get_blob(file)
            data = json.loads(blob.download_as_text())
            per_file[file] = self._transform_ls_entry(data)
        print(f"✅ Downloaded {len(per_file)} files, {sum(len(v) for v in per_file.values())} entries")
        return per_file

    def import_gcs_annotation_data(self) -> Dataset:
        """Backwards-compat: returns a single dataset spanning every annotation file."""
        per_file = self._download_gcs_annotations_by_file()
        all_json_data = [entry for entries in per_file.values() for entry in entries]
        return self.import_label_studio_data_from_json_data(all_json_data)

    def import_gcs_annotation_data_with_test_split(self, test_doc_blobs):
        """
        Download annotations from GCS and split at the document (file) level.

        Args:
            test_doc_blobs: set/list of GCS blob names that should be held out as test.
        Returns:
            (train_dataset, test_dataset) — each preprocessed into token/label Datasets.
        """
        per_file = self._download_gcs_annotations_by_file()
        test_set = set(test_doc_blobs)
        missing = test_set - set(per_file.keys())
        if missing:
            raise ValueError(f"Fixed-test docs not found in GCS: {sorted(missing)}")

        train_entries, test_entries = [], []
        for file, entries in per_file.items():
            target = test_entries if file in test_set else train_entries
            target.extend(entries)

        print(f"📊 Doc-level split: {len(per_file) - len(test_set)} train docs, {len(test_set)} test docs")
        train_ds = self.import_label_studio_data_from_json_data(train_entries)
        test_ds = self.import_label_studio_data_from_json_data(test_entries)
        return train_ds, test_ds
    
            
    def import_label_studio_data_from_single_json(
        self, json_path: Path = Path("tmp/sample-bpda-data.json")
    ) -> Dataset:
        """Load a Label Studio JSON file from local path and convert it to a Hugging Face Dataset."""
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        
        return self.import_label_studio_data_from_json_data(data)
    
    def import_label_studio_data_from_json_data(self, data: list) -> Dataset:
        """
        Convert Label Studio JSON data to a Hugging Face Dataset.
        Args:
            data: List of Label Studio annotation entries
        Returns:
            Dataset with tokens and labels
        """
        # Step 1. Smart chunking (handles long or short texts)
        # this will handle long texts by smartly chunking them into smaller segments
        chunked_dataset = self.preprocess_label_studio_data_for_long_text(json_data=data)

        # Step 2. Convert each chunk to tokens + labels
        examples = [
            self.process_one_label_studio_entry(entry) for entry in chunked_dataset
        ]
        # examples would be a list of dictionaries with keys "tokens" and "labels"
        # each item in the list is a chunk of the original text
        examples = [ex for ex in examples if ex is not None]
        print(f"Prepared {len(examples)} examples from {len(chunked_dataset)} chunks")

        return Dataset.from_list(examples)

    def preprocess_label_studio_data_for_long_text(
        self, json_path: Path = None, json_data: list = None
    ) -> Dataset:
        """
        Load a Label Studio JSON file or data and convert it to a Hugging Face Dataset.
        Handles long documents by smartly chunking them into multiple smaller segments
        that respect entity boundaries and token limits.
        
        Args:
            json_path: Optional path to a local JSON file
            json_data: Optional JSON data already loaded (list of Label Studio entries)
        """
        if json_data is not None:
            data = json_data
        elif json_path is not None:
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        else:
            raise ValueError("Either json_path or json_data must be provided")

        processed_examples = []

        for entry in tqdm(data, desc="Preprocessing long Label Studio entries"):
            text = entry["data"].get("text", "")
            if not text.strip():
                continue

            # Extract entity spans
            entities = []
            try:
                results = entry["annotations"][0]["result"]
            except (KeyError, IndexError):
                continue

            for r in results:
                if "value" not in r or "labels" not in r["value"]:
                    continue
                val = r["value"]
                entities.append(
                    {
                        "start": val["start"],
                        "end": val["end"],
                        # we assume that there is only one label per entity
                        "label": val["labels"][0],
                    }
                )

            # Tokenize entire text once to get offsets
            encoding = self.tokenizer(
                text,
                return_offsets_mapping=True,  # offset_mapping gives you the start and end tokens for each word
                add_special_tokens=False,
                # the truncation is False because we want to keep the entire text
                truncation=False,
            )
            offsets = encoding[
                "offset_mapping"
            ]  # we will get a long list of start and end indices for each word
            num_tokens = len(offsets)
            token_spans = [(s, e) for (s, e) in offsets if s is not None]

            max_tokens = (
                self.tokenizer.model_max_length
            )  # this is the maximum number of tokens that the model can handle
            # we will smartly chunk the text into smaller segments that are maximum max_tokens length
            chunk_start_tok = 0
            print(f"This model accepts maximum {max_tokens} as an input")
            print(f"We have {num_tokens} tokens in our text")
            if num_tokens > max_tokens:
                print(f"We will need to chunk the text into smaller segments")

            while chunk_start_tok < num_tokens:
                # reserve room for [CLS] and [SEP]
                chunk_end_tok = min(chunk_start_tok + max_tokens - 2, num_tokens)
                chunk_start_char = token_spans[chunk_start_tok][0]
                chunk_end_char = (
                    token_spans[chunk_end_tok - 1][1]
                    if chunk_end_tok <= num_tokens
                    else len(text)
                )

                # extend if an entity crosses the chunk boundary
                for ent in entities:
                    if ent["start"] < chunk_end_char < ent["end"]:
                        chunk_end_char = ent["end"]
                        for i, (s, e) in enumerate(token_spans):
                            if e >= chunk_end_char:
                                chunk_end_tok = i + 1
                                break

                # extract the chunk text
                chunk_text = text[chunk_start_char:chunk_end_char]

                # adjust entity spans relative to this chunk
                chunk_entities = []
                for ent in entities:
                    if (
                        ent["start"] >= chunk_start_char
                        and ent["end"] <= chunk_end_char
                    ):
                        chunk_entities.append(
                            {
                                "start": ent["start"] - chunk_start_char,
                                "end": ent["end"] - chunk_start_char,
                                "label": ent["label"],
                            }
                        )

                if chunk_text.strip():
                    processed_examples.append(
                        {"text": chunk_text, "entities": chunk_entities}
                    )

                chunk_start_tok = chunk_end_tok
            print(
                f"✅ Created {len(processed_examples)} chunks from {len(data)} documents"
            )
            print(
                f"This means we have splite the 1 whole document into {len(processed_examples)} chunks"
            )

        print(
            f"✅ In total, we have created {len(processed_examples)} chunks from {len(data)} documents"
        )
        return Dataset.from_list(processed_examples)

    def process_one_label_studio_entry(self, entry: Dict) -> Dict:
        """
        Process one pre-chunked example from preprocess_label_studio_data_for_long_text().
        Expects a dict like:
        {
            "text": "...",
            "entities": [
                {"start": 0, "end": 12, "label": "ORG"},
                {"start": 35, "end": 39, "label": "PROJECT"}
            ]
        }
        Returns:
            {
                "tokens": [...],
                "labels": [...]
            }
        """

        text = entry.get("text")
        entities = entry.get("entities", [])
        if not text:
            print("⚠️ Skipping entry with no text.")
            return None

        # Tokenize with offsets to align character spans
        encoding = self.tokenizer(
            text,
            return_offsets_mapping=True,
            add_special_tokens=False,
        )
        tokens = self.tokenizer.convert_ids_to_tokens(encoding["input_ids"])
        offsets = encoding["offset_mapping"]

        # Default all tokens to "O"
        labels = [self.NULL_LABEL] * len(tokens)

        # Assign BIO labels based on entity spans
        for ent in entities:
            ent_start, ent_end, ent_label = ent["start"], ent["end"], ent["label"]
            for i, (start, end) in enumerate(offsets):
                if start is None or end is None:
                    continue
                if start >= ent_start and end <= ent_end:
                    prefix = "B-" if start == ent_start else "I-"
                    label_tag = prefix + ent_label
                    labels[i] = (
                        label_tag if label_tag in self.label_to_id else self.NULL_LABEL
                    )

        return {"tokens": tokens, "labels": labels}

    def add_labels_in_model_format(self, batch: Dict) -> Dict:
        """Add labels in model-ready format."""
        tokens_batch = batch["tokens"]  # list of token lists
        labels_batch = batch["labels"]  # list of label lists

        # Tokenize all examples together
        tokenized = self.tokenizer(
            tokens_batch,
            truncation=True,
            is_split_into_words=True,
            padding=False,  # dynamic padding later by collator
        )

        all_label_ids = []

        # For each example in the batch
        for i, labels in enumerate(labels_batch):
            word_ids = tokenized.word_ids(batch_index=i)
            label_ids = []

            for word_idx in word_ids:
                # ✅ Guard against None (special tokens) and out-of-range indices
                if word_idx is None or word_idx >= len(labels):
                    label_ids.append(-100)
                else:
                    label = labels[word_idx]
                    label_ids.append(
                        self.label_to_id.get(label, self.label_to_id[self.NULL_LABEL])
                    )

            all_label_ids.append(label_ids)

        tokenized["labels"] = all_label_ids
        return tokenized

    def _downsample_no_entity_chunks(self, dataset: Dataset, keep_fraction: float) -> Dataset:
        """Return dataset with NO_ENTITIES chunks downsampled to keep_fraction."""
        if keep_fraction >= 1.0:
            return dataset
        print(f"🎲 Downsampling NO_ENTITIES chunks (keeping {keep_fraction * 100:.0f}%)...")
        has_entities = []
        for example in tqdm(dataset, desc="Scanning chunks for entities"):
            labels = example["labels"]
            has_entities.append(any(lbl != self.NULL_LABEL for lbl in labels))
        num_with = sum(has_entities)
        num_without = len(has_entities) - num_with
        print(f"   Before: {len(dataset)} chunks ({num_with} with, {num_without} without)")

        import random as _random
        rng = _random.Random(42)
        keep_idx = []
        for i, has_ent in enumerate(has_entities):
            if has_ent or rng.random() < keep_fraction:
                keep_idx.append(i)
        dataset = dataset.select(keep_idx)
        print(f"   After:  {len(dataset)} chunks (removed {num_without - (len(keep_idx) - num_with)} no-entity chunks)")
        return dataset

    def prepare_train_and_test_data(self, test_doc_blobs, downsample_no_entities: float = 1.0):
        """
        Document-level split: given fixed test doc blob names, return
        (train_tokenized, test_tokenized) Datasets ready for training.
        Downsampling only applies to training data.
        """
        print("🧩 Preparing train/test data with fixed test split...")
        train_ds, test_ds = self.import_gcs_annotation_data_with_test_split(test_doc_blobs)
        train_ds = self._downsample_no_entity_chunks(train_ds, downsample_no_entities)
        train_tok = train_ds.map(self.add_labels_in_model_format, batched=True)
        test_tok = test_ds.map(self.add_labels_in_model_format, batched=True)
        print(f"✅ Train: {len(train_tok)} chunks | Test: {len(test_tok)} chunks (fixed)")
        return train_tok, test_tok

    def prepare_model_input_data(self, json_path: Path = None, downsample_no_entities: float = 0.15) -> Dataset:
        """
        Full preprocessing pipeline:
        1. Load and chunk long Label Studio JSONs (from GCS or local file)
        2. Tokenize and align BIO labels
        3. Downsample chunks with no entities to reduce class imbalance
        Returns a model-ready Hugging Face Dataset with input_ids, attention_mask, and labels.

        Args:
            json_path: Optional path to a local JSON file. If None, loads from GCS storage.
            downsample_no_entities: Keep this fraction of NO_ENTITIES chunks (default 0.15 = 15%)
        """
        print("🧩 Preparing model input data...")

        # Step 1. Load & preprocess (handles long or short docs automatically)
        if json_path is None:
            print("📦 Loading data from GCS...")
            dataset = self.import_gcs_annotation_data()
        else:
            print(f"📂 Loading data from local file: {json_path}")
            dataset = self.import_label_studio_data_from_single_json(json_path)

        # Step 2. Downsample NO_ENTITIES chunks
        if downsample_no_entities < 1.0:
            print(f"🎲 Downsampling NO_ENTITIES chunks (keeping {downsample_no_entities*100:.0f}%)...")

            # Identify which examples have no entities
            has_entities = []
            for example in tqdm(dataset, desc="Scanning chunks for entities"):
                labels = example["labels"]
                # Check if any label is not "O"
                has_any_entity = any(label != self.NULL_LABEL for label in labels)
                has_entities.append(has_any_entity)

            # Count
            num_with_entities = sum(has_entities)
            num_without_entities = len(has_entities) - num_with_entities

            print(f"   Before: {len(dataset)} chunks ({num_with_entities} with entities, {num_without_entities} without)")

            # Keep all with entities, downsample those without
            import random
            random.seed(42)

            indices_to_keep = []
            for i, has_ent in enumerate(has_entities):
                if has_ent:
                    # Keep all chunks with entities
                    indices_to_keep.append(i)
                else:
                    # Randomly keep downsample_no_entities fraction of chunks without entities
                    if random.random() < downsample_no_entities:
                        indices_to_keep.append(i)

            dataset = dataset.select(indices_to_keep)

            num_kept_without = len(indices_to_keep) - num_with_entities
            print(f"   After:  {len(dataset)} chunks ({num_with_entities} with entities, {num_kept_without} without)")
            print(f"   Removed {num_without_entities - num_kept_without} NO_ENTITIES chunks")

        # Step 3. Tokenize and align labels
        tokenized_dataset = dataset.map(self.add_labels_in_model_format, batched=True)

        print(f"✅ Prepared {len(tokenized_dataset)} examples ready for training.")
        return tokenized_dataset

    def _create_stratification_labels(self, dataset: Dataset) -> list:
        """
        Stratify based on the rarest entity type present in each example.
        This ensures rare entities (like ZONING_RELIEF) are in both train/val sets.
        """
        from config.labels import BASE_ENTITY_TYPES

        # Priority order: rarest first (based on actual data distribution)
        entity_priority = {
            "ZONING_RELIEF": 0,        # Rarest (2.1%)
            "PROPERTY_USAGE": 1,       # (6.4%)
            "ZONING_DISTRICT": 2,      # (6.3%)
            "EXPECTED_IMPACT": 3,      # (10.7%)
            "LOCATION_CONTEXT": 4,     # (18.3%)
            "CONSTRUCTION_DETAILS": 5, # (25.3%)
            "ARTICLE_REFERENCE": 6,    # Most common (28.7%)
        }

        stratification_labels = []

        for example in dataset:
            labels = example["labels"]
            present_types = set()

            for label_id in labels:
                if label_id != -100:
                    label_name = self.id_to_label.get(label_id, "O")
                    if label_name != "O":
                        entity_type = label_name.split("-")[1] if "-" in label_name else label_name
                        present_types.add(entity_type)

            # Use the rarest entity type as the stratification label
            if present_types:
                rarest = min(present_types, key=lambda x: entity_priority.get(x, 999))
                strat_label = rarest
            else:
                strat_label = "NO_ENTITIES"

            stratification_labels.append(strat_label)

        return stratification_labels

    def train(self, batch_size=8, epochs=3, learning_rate=2e-5, json_path=None, downsample_no_entities=0.15, use_stratification=True, class_weighted_loss=True, fixed_test_docs=None):
        """
        Train the NER model with automatic Weights & Biases tracking.

        Args:
            batch_size: Training batch size per device
            epochs: Number of training epochs
            learning_rate: Learning rate for optimizer
            json_path: Optional path to local JSON file. If None, loads from GCS storage.
            downsample_no_entities: Fraction of NO_ENTITIES chunks to keep (0.15 = keep 15%, remove 85%, 1.0 = keep all)
            use_stratification: If True, split train/val stratified by rarest entity type; if False, random split
            class_weighted_loss: If True, weight the NULL/O label at 0.1x in CE loss; if False, uniform weights (baseline)
            fixed_test_docs: Optional list of GCS blob names to hold out as a fixed test set. When provided,
                             docs are split at the document level before chunking and the model is also evaluated
                             on the fixed test each epoch (logged under test/*). Best-val checkpoint is tracked
                             and its test metrics reported as test/best_*.
        """
        test_dataset = None
        if fixed_test_docs is not None and len(fixed_test_docs) > 0:
            train_pool, test_dataset = self.prepare_train_and_test_data(
                test_doc_blobs=fixed_test_docs,
                downsample_no_entities=downsample_no_entities,
            )
            dataset = train_pool
        else:
            # Split the dataset into training and validation sets
            dataset = self.prepare_model_input_data(json_path=json_path, downsample_no_entities=downsample_no_entities)

        if use_stratification:
            # Create stratification labels (one label per entity type, prioritizing rare entities)
            print("🔀 Creating stratified split by rarest entity type...")
            stratification_labels = self._create_stratification_labels(dataset)

            from collections import Counter
            from datasets import ClassLabel

            strat_counts = Counter(stratification_labels)
            print(f"📊 Stratification by entity type:")
            for label, count in sorted(strat_counts.items(), key=lambda x: x[1]):
                print(f"   - {label}: {count} examples")

            # Convert to ClassLabel format (required by HuggingFace)
            unique_labels = sorted(set(stratification_labels))
            label_to_id = {label: i for i, label in enumerate(unique_labels)}
            stratification_ids = [label_to_id[label] for label in stratification_labels]

            dataset = dataset.add_column("_strat_label", stratification_ids)
            new_features = dataset.features.copy()
            new_features["_strat_label"] = ClassLabel(names=unique_labels)
            dataset = dataset.cast(new_features)

            # Perform stratified split (with fallback for edge cases)
            try:
                split = dataset.train_test_split(
                    test_size=0.1,
                    stratify_by_column="_strat_label"
                )
                print("✓ Stratified split complete")
            except ValueError as e:
                print(f"⚠️  Stratified split failed: {e}")
                print(f"   Falling back to random split (dataset too small for stratification)")
                dataset = dataset.remove_columns(["_strat_label"])
                split = dataset.train_test_split(test_size=0.1)
                print("✓ Random split complete")

            train_dataset = split["train"]
            val_dataset = split["test"]
            # Remove stratification column and keep only model inputs
            if "_strat_label" in train_dataset.column_names:
                train_dataset = train_dataset.remove_columns(["_strat_label"])
                val_dataset = val_dataset.remove_columns(["_strat_label"])
        else:
            print("🔀 Stratification disabled — using random 90/10 split")
            split = dataset.train_test_split(test_size=0.1, seed=42)
            train_dataset = split["train"]
            val_dataset = split["test"]

        cols_to_remove = [
            col for col in train_dataset.column_names
            if col not in ["input_ids", "attention_mask", "labels"]
        ]
        if cols_to_remove:
            train_dataset = train_dataset.remove_columns(cols_to_remove)
            val_dataset = val_dataset.remove_columns(cols_to_remove)

        # ✅ Initialize wandb run with auto-generated name
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        model_short_name = self.model_name.split("/")[-1]  # e.g., "legal-bert-base-uncased"

        # Descriptive tags that capture the key knobs being compared
        strat_tag = "strat" if use_stratification else "nostrat"
        down_tag = f"down{int(downsample_no_entities * 100)}" if downsample_no_entities < 1.0 else "full"
        cw_tag = "cw" if class_weighted_loss else "nocw"
        test_tag = "fixedtest" if test_dataset is not None else "randomval"
        config_tag = f"{strat_tag}-{down_tag}-{cw_tag}-{test_tag}"
        run_name = f"{model_short_name}-e{epochs}-bs{batch_size}-{config_tag}-{timestamp}"

        wandb.init(
            project="spatially-development-plans-ner",
            name=run_name,
            config={
                "model_name": self.model_name,
                "batch_size": batch_size,
                "epochs": epochs,
                "learning_rate": learning_rate,
                "train_size": len(train_dataset),
                "val_size": len(val_dataset),
                "test_size": len(test_dataset) if test_dataset is not None else 0,
                "num_labels": len(self.label_to_id),
                "labels": list(self.label_to_id.keys()),
                "device": str(self.device),
                "data_source": "gcs" if json_path is None else "local",
                "downsample_no_entities": downsample_no_entities,
                "use_stratification": use_stratification,
                "class_weighted_loss": class_weighted_loss,
                "null_label_weight": 0.1 if class_weighted_loss else 1.0,
                "fixed_test": test_dataset is not None,
                "config_tag": config_tag,
            },
            tags=[
                "ner",
                "development-plans",
                "token-classification",
                "spatially",
                strat_tag,
                down_tag,
                cw_tag,
                test_tag,
            ],
        )

        print(f"📊 B:")
        print(f"  - Batch size: {batch_size}")
        print(f"  - Device: {self.device}")
        if self.device.type != "cuda":
            print("⚠️ Warning: Using CPU for training. This may be slow.")
        
        # Log dataset info
        wandb.log({
            "dataset/total_examples": len(dataset),
            "dataset/train_examples": len(train_dataset),
            "dataset/val_examples": len(val_dataset),
        })

        # ✅ Create a data collator for dynamic padding
        data_collator = DataCollatorForTokenClassification(tokenizer=self.tokenizer)

        # ✅ Use it in the DataLoader
        train_loader = DataLoader(
            train_dataset, batch_size=batch_size, shuffle=True, collate_fn=data_collator
        )
        val_loader = DataLoader(
            val_dataset, batch_size=batch_size, shuffle=False, collate_fn=data_collator
        )
        test_loader = None
        if test_dataset is not None:
            cols_to_remove = [
                col for col in test_dataset.column_names
                if col not in ["input_ids", "attention_mask", "labels"]
            ]
            if cols_to_remove:
                test_dataset = test_dataset.remove_columns(cols_to_remove)
            test_loader = DataLoader(
                test_dataset, batch_size=batch_size, shuffle=False, collate_fn=data_collator
            )

        # optimizer
        optimizer = AdamW(self.model.parameters(), lr=learning_rate)

        device = self.device

        # ============================
        # 🔧 Class-weighted loss (optional)
        # ============================
        # When enabled: down-weight the "O" label so entity labels get more
        # gradient signal. When disabled: uniform weights (baseline).
        num_labels = len(self.label_to_id)
        class_weights = torch.ones(num_labels, device=device)
        null_label_id = self.label_to_id[self.NULL_LABEL]
        if class_weighted_loss:
            class_weights[null_label_id] = 0.1

        loss_fn = torch.nn.CrossEntropyLoss(
            weight=class_weights,
            ignore_index=-100,  # ignore padded / special-token positions
        )
        self._loss_fn_for_eval = loss_fn  # share with evaluate() so eval uses same weighting

        # Track global step for detailed logging
        global_step = 0

        # train the model
        for epoch in range(epochs):
            print(f"Epoch {epoch+1}/{epochs}")
            self.model.train()
            total_loss = 0

            for batch in tqdm(train_loader, desc="Training"):
                batch = {
                    k: v.to(device)
                    for k, v in batch.items()
                    if isinstance(v, torch.Tensor)
                }

                # Forward pass (we'll compute loss manually with class weights)
                outputs = self.model(
                    input_ids=batch["input_ids"],
                    attention_mask=batch["attention_mask"],
                    labels=None,  # avoid built-in loss
                )

                logits = outputs.logits  # [batch, seq_len, num_labels]
                labels = batch["labels"]  # [batch, seq_len]

                # Flatten for CrossEntropyLoss: (N * T, C) vs (N * T)
                loss = loss_fn(
                    logits.view(-1, logits.size(-1)),
                    labels.view(-1),
                )

                total_loss += loss.item()

                loss.backward()
                optimizer.step()
                optimizer.zero_grad()
                global_step += 1

                # Log batch loss every 10 steps
                if global_step % 10 == 0:
                    wandb.log({
                        "train/batch_loss": loss.item(),
                        "train/global_step": global_step,
                    }, step=global_step)

            avg_train_loss = total_loss / len(train_loader)
            print(f"Average training loss: {avg_train_loss:.4f}")

            # Evaluate on val (loss + entity-level metrics)
            avg_val_loss, val_metrics = self.evaluate(val_loader, device)
            print(
                f"val_loss={avg_val_loss:.4f}  "
                f"P={val_metrics['val/precision']:.3f}  "
                f"R={val_metrics['val/recall']:.3f}  "
                f"F1={val_metrics['val/f1']:.3f}"
            )

            # Evaluate on fixed test if provided (the honest comparison metric)
            test_metrics_renamed = {}
            avg_test_loss = None
            if test_loader is not None:
                avg_test_loss, test_metrics = self.evaluate(test_loader, device)
                # Rename val/* -> test/* for the fixed-test metrics
                test_metrics_renamed = {
                    k.replace("val/", "test/", 1): v for k, v in test_metrics.items()
                }
                test_metrics_renamed["test/epoch_loss"] = avg_test_loss
                print(
                    f"test_loss={avg_test_loss:.4f}  "
                    f"P={test_metrics_renamed['test/precision']:.3f}  "
                    f"R={test_metrics_renamed['test/recall']:.3f}  "
                    f"F1={test_metrics_renamed['test/f1']:.3f}"
                )

            # Track the best-val epoch and record test metrics at that epoch
            if not hasattr(self, "_best_val_loss") or avg_val_loss < self._best_val_loss:
                self._best_val_loss = avg_val_loss
                self._best_val_epoch = epoch + 1
                self._best_test_metrics_at_best_val = dict(test_metrics_renamed)

            # Log epoch metrics
            wandb.log({
                "train/epoch_loss": avg_train_loss,
                "val/epoch_loss": avg_val_loss,
                "epoch": epoch + 1,
                **val_metrics,
                **test_metrics_renamed,
            }, step=global_step)

        # Headline numbers: test metrics at the best-val-loss checkpoint
        if hasattr(self, "_best_val_epoch") and self._best_test_metrics_at_best_val:
            print(
                f"\n🏁 Best-val epoch: {self._best_val_epoch}  "
                f"(val_loss={self._best_val_loss:.4f}). "
                f"Reporting test metrics at that epoch as headline numbers."
            )
            headline = {
                f"headline/{k.replace('test/', '')}": v
                for k, v in self._best_test_metrics_at_best_val.items()
            }
            headline["headline/best_val_epoch"] = self._best_val_epoch
            headline["headline/best_val_loss"] = self._best_val_loss
            wandb.log(headline, step=global_step)
            for k, v in headline.items():
                wandb.run.summary[k] = v
                print(f"  {k}: {v}")

        # Save model locally, then upload to GCS if on Vertex AI
        aip_model_dir = os.environ.get("AIP_MODEL_DIR")

        # Always save to local tmp directory first
        local_model_dir = "tmp"
        model_path = f"{local_model_dir}/ner_model"
        tokenizer_path = f"{local_model_dir}/ner_tokenizer"

        print(f"\n💾 Saving model to local directory: {model_path}")
        
        # Set label mappings in model config before saving
        self.model.config.label2id = self.label_to_id
        self.model.config.id2label = self.id_to_label
        
        self.model.save_pretrained(model_path)
        self.tokenizer.save_pretrained(tokenizer_path)
        print(f"✅ Model saved locally")

        # Upload to GCS if running on Vertex AI
        if aip_model_dir:
            print(f"\n☁️  Uploading to GCS: {aip_model_dir}")

            # Extract bucket and path from gs:// URL
            gcs_path = aip_model_dir.replace("gs://", "")
            bucket_name = gcs_path.split("/")[0]
            gcs_prefix = "/".join(gcs_path.split("/")[1:])

            # Get GCP project from environment
            gcp_project = os.environ.get("GCP_PROJECT")

            # Initialize GCS client
            gcs_storage = GCPStorage(gcp_project=gcp_project, bucket_name=bucket_name)

            # Upload model files
            gcs_storage.upload_dir(
                source_path=model_path,
                destination_path=f"{gcs_prefix}ner_model"
            )

            # Upload tokenizer files
            gcs_storage.upload_dir(
                source_path=tokenizer_path,
                destination_path=f"{gcs_prefix}ner_tokenizer"
            )

            print(f"✅ Model uploaded to: {aip_model_dir}ner_model")
            print(f"✅ Tokenizer uploaded to: {aip_model_dir}ner_tokenizer")

        # Log model as artifact (optional but recommended)
        model_artifact = wandb.Artifact(
            name="ner-model",
            type="model",
            description=f"NER model trained on {len(train_dataset)} examples"
        )
        model_artifact.add_dir(model_path)
        wandb.log_artifact(model_artifact)

        # Finish the wandb run
        wandb.finish()

        print("✅ Training completed and logged to Weights & Biases")

    def evaluate(self, loader: DataLoader, device: torch.device) -> Tuple[float, Dict]:
        """
        Evaluation loop that mirrors the training loss AND computes entity-level metrics.

        - Uses the same class-weighted CrossEntropyLoss for comparable val loss
        - Ignores padded positions (-100)
        - Computes entity-level P/R/F1 via seqeval (the standard for NER),
          plus per-entity-type F1 so class imbalance is visible in wandb.

        Returns:
            (avg_loss, metrics_dict) where metrics_dict contains
              - val/precision, val/recall, val/f1 (micro / entity-level)
              - val/f1/<ENTITY_TYPE> for each entity type
        """
        self.model.eval()
        total_loss = 0

        # Use the same loss fn the training loop is using (set on self before training
        # starts). Falls back to a uniform CE if not yet set (e.g. if called standalone).
        loss_fn = getattr(self, "_loss_fn_for_eval", None)
        if loss_fn is None:
            loss_fn = torch.nn.CrossEntropyLoss(ignore_index=-100)

        all_true_labels: List[List[str]] = []
        all_pred_labels: List[List[str]] = []

        with torch.no_grad():
            for batch in tqdm(loader, desc="Evaluating"):
                batch = {
                    k: v.to(device)
                    for k, v in batch.items()
                    if isinstance(v, torch.Tensor)
                }

                outputs = self.model(
                    input_ids=batch["input_ids"],
                    attention_mask=batch["attention_mask"],
                    labels=None,
                )
                logits = outputs.logits
                labels = batch["labels"]

                loss = loss_fn(
                    logits.view(-1, logits.size(-1)),
                    labels.view(-1),
                )
                total_loss += loss.item()

                preds = logits.argmax(dim=-1)  # [B, T]
                preds_cpu = preds.detach().cpu().tolist()
                labels_cpu = labels.detach().cpu().tolist()

                for pred_seq, label_seq in zip(preds_cpu, labels_cpu):
                    true_tags: List[str] = []
                    pred_tags: List[str] = []
                    for p, l in zip(pred_seq, label_seq):
                        if l == -100:
                            continue
                        true_tags.append(self.id_to_label.get(l, self.NULL_LABEL))
                        pred_tags.append(self.id_to_label.get(p, self.NULL_LABEL))
                    if true_tags:
                        all_true_labels.append(true_tags)
                        all_pred_labels.append(pred_tags)

        avg_loss = total_loss / max(len(loader), 1)

        # seqeval computes entity-level metrics (span match, not token match)
        metrics: Dict[str, float] = {
            "val/precision": seq_precision_score(all_true_labels, all_pred_labels, zero_division=0),
            "val/recall": seq_recall_score(all_true_labels, all_pred_labels, zero_division=0),
            "val/f1": seq_f1_score(all_true_labels, all_pred_labels, zero_division=0),
        }

        # Per-entity-type metrics from the classification report
        report = seq_classification_report(
            all_true_labels, all_pred_labels, output_dict=True, zero_division=0
        )
        for entity_type in BASE_ENTITY_TYPES:
            if entity_type in report:
                metrics[f"val/f1/{entity_type}"] = report[entity_type]["f1-score"]
                metrics[f"val/precision/{entity_type}"] = report[entity_type]["precision"]
                metrics[f"val/recall/{entity_type}"] = report[entity_type]["recall"]
                metrics[f"val/support/{entity_type}"] = report[entity_type]["support"]

        return avg_loss, metrics
