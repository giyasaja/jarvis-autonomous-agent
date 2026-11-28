import json
import re
from datetime import datetime
from pathlib import Path

try:
    import chromadb
    CHROMA_AVAILABLE = True
except ImportError:
    CHROMA_AVAILABLE = False


class JarvisMemoryManager:
    """Mengelola Skill Library lokal dan Long-Term Memory berbasis ChromaDB."""

    def __init__(self, skills_dir: str = "./skills", chroma_dir: str = "./chroma_db"):
        self.skills_dir = Path(skills_dir).resolve()
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        self.registry_file = self.skills_dir / "registry.json"

        self.chroma_dir = Path(chroma_dir).resolve()
        self.chroma_dir.mkdir(parents=True, exist_ok=True)

        if CHROMA_AVAILABLE:
            self.client = chromadb.PersistentClient(path=str(self.chroma_dir))
            self.skills_col = self.client.get_or_create_collection(name="skill_library")
            self.memory_col = self.client.get_or_create_collection(name="long_term_memory")
        else:
            self.client = None

    def _sanitize_skill_name(self, name: str) -> str:
        clean = re.sub(r"[^a-zA-Z0-9_]", "_", name.lower().strip())
        clean = re.sub(r"_+", "_", clean).strip("_")
        if not clean.startswith("skill_"):
            clean = f"skill_{clean}"
        return clean[:50]

    def _load_registry(self) -> dict:
        if not self.registry_file.exists():
            return {}
        try:
            return json.loads(self.registry_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_registry(self, data: dict):
        self.registry_file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    # =========================================================================
    # 1. SKILL LIBRARY (BELAJAR SEKALI, EKSEKUSI LOKAL)
    # =========================================================================

    def save_skill(self, skill_name: str, description: str, tags: str, code: str) -> str:
        """Menyimpan skrip terverifikasi ke folder skills/ dan mengindeksnya ke ChromaDB."""
        clean_name = self._sanitize_skill_name(skill_name)
        file_path = self.skills_dir / f"{clean_name}.py"
        now = datetime.now().isoformat(timespec="seconds")

        header = (
            f"# SKILL: {clean_name}\n"
            f"# DESKRIPSI: {description}\n"
            f"# TAGS: {tags}\n"
            f"# DIPERBARUI: {now}\n\n"
        )
        if not code.lstrip().startswith("# SKILL:"):
            code_to_write = header + code
        else:
            code_to_write = code

        file_path.write_text(code_to_write, encoding="utf-8")

        # Simpan ke indeks JSON
        registry = self._load_registry()
        registry[clean_name] = {
            "filename": file_path.name,
            "description": description,
            "tags": tags,
            "updated_at": now
        }
        self._save_registry(registry)

        # Indeks secara semantik ke ChromaDB
        if self.client:
            doc_text = f"{clean_name} | {description} | Keywords: {tags}"
            self.skills_col.upsert(
                ids=[clean_name],
                documents=[doc_text],
                metadatas=[{
                    "filename": file_path.name,
                    "description": description,
                    "tags": tags,
                    "updated_at": now
                }]
            )

        return f"[SKILL SAVED] '{file_path.name}' berhasil disimpan ke Skill Library & diindeks di ChromaDB."

    def search_skills(self, query: str, top_k: int = 3) -> list[dict]:
        """Mencari skill yang paling relevan berdasarkan makna perintah user."""
        if self.client:
            total = self.skills_col.count()
            if total == 0:
                return []
            res = self.skills_col.query(
                query_texts=[query],
                n_results=min(top_k, total)
            )
            results = []
            metas = res.get("metadatas", [[]])[0]
            dists = res.get("distances", [[]])[0]
            for meta, dist in zip(metas, dists):
                results.append({
                    "filename": meta.get("filename"),
                    "description": meta.get("description"),
                    "tags": meta.get("tags"),
                    "distance": round(float(dist), 4)
                })
            return results

        # Fallback jika ChromaDB belum terpasang
        registry = self._load_registry()
        q_words = set(query.lower().split())
        matched = []
        for k, v in registry.items():
            text = f"{k} {v['description']} {v['tags']}".lower()
            if any(w in text for w in q_words):
                matched.append(v)
        return matched[:top_k]

    def list_all_skills(self) -> list[dict]:
        registry = self._load_registry()
        return list(registry.values())

    # =========================================================================
    # 2. LONG-TERM MEMORY (FAKTA, ATURAN DOSEN & SELF-REFLECTION)
    # =========================================================================

    def save_memory(self, category: str, content: str, context: str = "") -> str:
        """Menyimpan fakta baru, preferensi, atau pelajaran perbaikan bug ke memori jangka panjang."""
        now = datetime.now().isoformat(timespec="seconds")
        mem_id = f"mem_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}"
        full_text = f"[{category.upper()}] {content}" + (f" (Konteks: {context})" if context else "")

        if self.client:
            self.memory_col.upsert(
                ids=[mem_id],
                documents=[full_text],
                metadatas=[{
                    "category": category,
                    "context": context,
                    "timestamp": now
                }]
            )

        backup_file = Path("./learned_skills.jsonl").resolve()
        with open(backup_file, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "timestamp": now,
                "category": category,
                "content": content,
                "context": context
            }, ensure_ascii=False) + "\n")

        return f"[LONG-TERM MEMORY SAVED] Tersimpan di kategori '{category}'."

    def recall_memories(self, query: str, top_k: int = 5) -> list[str]:
        """Menarik ingatan jangka panjang yang paling relevan dengan tugas saat ini."""
        if self.client:
            total = self.memory_col.count()
            if total == 0:
                return []
            res = self.memory_col.query(
                query_texts=[query],
                n_results=min(top_k, total)
            )
            return res.get("documents", [[]])[0]

        backup_file = Path("./learned_skills.jsonl").resolve()
        if not backup_file.exists():
            return []
        lines = backup_file.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
        return lines[-top_k:]