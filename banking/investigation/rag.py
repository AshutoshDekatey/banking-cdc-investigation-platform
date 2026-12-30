"""Qdrant dense + BM25 hybrid RAG, adapted from the standalone AI project."""
import hashlib
import json
import math
import os
import re
from datetime import date
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from qdrant_client import QdrantClient, models
from rank_bm25 import BM25Okapi

from banking.investigation.schemas import Policy
from banking.operations import canonical

MODEL = "sentence-transformers/all-MiniLM-L6-v2"
CORPUS = Path(__file__).with_name("policies.json")


def tokens(text):
    return re.findall(r"[a-z0-9]+", text.lower())


class LearnedEncoder:
    name = "fastembed-0.7.3:" + MODEL

    def __init__(self):
        from fastembed import TextEmbedding
        self.model = TextEmbedding(MODEL, cache_dir=os.getenv("M3_MODEL_CACHE", ".cache/m3-model"), threads=2,
                                   local_files_only=os.getenv("M3_MODEL_LOCAL_ONLY","0")=="1")

    def encode(self, texts):
        return [vector.tolist() for vector in self.model.embed(texts, batch_size=16)]


class TestEncoder:
    """Explicit deterministic plumbing fixture, not semantic retrieval."""
    name = "test-only-hash-v1"
    __test__ = False

    def encode(self, texts):
        vectors = []
        for text in texts:
            vector = [0.0] * 256
            for token in tokens(text):
                vector[int(hashlib.sha256(token.encode()).hexdigest()[:8], 16) % 256] += 1
            norm = math.sqrt(sum(x*x for x in vector)) or 1
            vectors.append([x/norm for x in vector])
        return vectors


def load_policies():
    docs = [Policy.model_validate(raw).model_dump(mode="json") for raw in json.loads(CORPUS.read_text())]
    identities = [(d["policy_id"], d["version"]) for d in docs]
    if len(set(identities)) != len(identities):
        raise ValueError("Duplicate policy version")
    # Each curated, bounded policy is a single chunk; no padding or invented text.
    return [d | {"chunk_id": f'{d["policy_id"]}:v{d["version"]}:0'} for d in docs]


def eligible(doc, as_of):
    when = date.fromisoformat(str(as_of))
    return doc["approved"] is True and date.fromisoformat(doc["effective_from"]) <= when < date.fromisoformat(doc["effective_to"])


def embed_text(doc):
    return doc["title"] + " " + doc["topic"].replace("_"," ") + " " + doc["text"]


class PolicyIndex:
    def __init__(self, encoder=None, url=None, path=":memory:"):
        self.encoder = encoder if encoder is not None else LearnedEncoder()
        self.client = QdrantClient(url=url, timeout=15) if url else QdrantClient(location=path)
        self.docs = load_policies()
        digest = hashlib.sha256(canonical([self.encoder.name,self.docs]).encode()).hexdigest()[:20]
        self.collection = "banking_m3_" + digest
        self.by_chunk = {d["chunk_id"]: d for d in self.docs}

    def ingest(self):
        vectors = self.encoder.encode([embed_text(d) for d in self.docs])
        if not self.client.collection_exists(self.collection):
            self.client.create_collection(self.collection, vectors_config=models.VectorParams(size=len(vectors[0]), distance=models.Distance.COSINE))
        self.client.upsert(self.collection, [
            models.PointStruct(id=str(uuid5(NAMESPACE_URL, d["chunk_id"])), vector=v,
                               payload=d | {"encoder":self.encoder.name})
            for d,v in zip(self.docs,vectors,strict=True)
        ],wait=True)
        count = self.client.count(self.collection, exact=True).count
        if count != len(self.docs):
            raise ValueError("Policy collection contains unexpected documents")
        return count

    def search(self, query, as_of, k=4):
        # Verify every payload matches the known corpus before ranking.
        points, offset = self.client.scroll(self.collection, limit=100, with_payload=True)
        if offset is not None or len(points)!=len(self.docs):
            raise ValueError("Unexpected policy collection size")
        for p in points:
            doc = self.by_chunk.get(p.payload.get("chunk_id"))
            if doc is None or p.payload != doc | {"encoder":self.encoder.name}:
                raise ValueError("Unexpected document or encoder")
        candidates = [p for p in points if eligible(p.payload,as_of)]
        if not candidates:
            return []
        ids = [p.id for p in candidates]
        condition = models.Filter(must=[models.HasIdCondition(has_id=ids)])
        dense = self.client.query_points(self.collection, query=self.encoder.encode([query])[0],
                    query_filter=condition, limit=len(candidates)).points
        bm25 = BM25Okapi([tokens(embed_text(p.payload)) for p in candidates])
        scores = bm25.get_scores(tokens(query))
        lexical = [p for _,p in sorted(zip(scores,candidates),key=lambda x:(-x[0],str(x[1].id)))]
        total = {}
        for ranking in (dense,lexical):
            for rank,p in enumerate(ranking,1):
                total[p.id] = total.get(p.id,0)+1/(60+rank)
        lookup = {p.id:p.payload for p in candidates}
        return [self.by_chunk[lookup[pid]["chunk_id"]] for pid in sorted(total,key=lambda i:(-total[i],str(i)))[:k]]

    def close(self):
        self.client.close()


def make_index():
    mode = os.getenv("M3_EMBEDDER","learned")
    if mode not in ("learned","test"):
        raise ValueError("M3_EMBEDDER must be learned or test")
    return PolicyIndex(encoder=TestEncoder() if mode=="test" else None,
                       url=os.getenv("M3_QDRANT_URL"))
