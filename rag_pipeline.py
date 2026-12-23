from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import Any, List, Optional, Set

import chromadb
import openpyxl
from dotenv import load_dotenv
from langchain_core.documents import Document
from langchain_community.document_loaders import DirectoryLoader, TextLoader
from langchain_docling import DoclingLoader
from langchain_docling.loader import ExportType
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_cohere import CohereEmbeddings
from langchain_chroma import Chroma
from langchain_google_genai import ChatGoogleGenerativeAI


# -----------------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------------

load_dotenv()

DOCUMENTS_DIR = Path(os.getenv("DOCUMENTS_DIR", "documents"))
CHROMA_DIR = Path(os.getenv("CHROMA_DIR", "db/chrom_db"))
COLLECTION_NAME = os.getenv("CHROMA_COLLECTION", "enterprise_docs")
COHERE_EMBEDDING_MODEL = os.getenv("COHERE_EMBEDDING_MODEL", "embed-v5.0-pro")
LLM_MODEL = os.getenv("LLM_MODEL", "")
TOP_K = int(os.getenv("RAG_TOP_K", "3"))

SUPPORTED_EXTENSIONS = {".txt", ".md", ".pdf", ".xlsx"}

# Map a physical filename to the exact resource ID used in your Descope schema.
# If a filename already matches its FGA doc ID (without its extension), no
# override is necessary.
DOC_ID_OVERRIDES = {
    # "engineering_specs.pdf": "eng_specs_auth_001",
    # "salary.xlsx": "salary_data_2026",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("enterprise-rag")

_vector_store: Optional[Chroma] = None
_descope_client: Any = None



# -----------------------------------------------------------------------------
# Client initialization
# -----------------------------------------------------------------------------

def get_embeddings() -> CohereEmbeddings:
    """Return the same embedding model for indexing and querying."""
    if not os.getenv("COHERE_API_KEY"):
        raise RuntimeError("COHERE_API_KEY is missing. Add it to your .env file.")
    return CohereEmbeddings(model="embed-v5.0-pro")


def get_descope_client():
    """Create the Descope management client lazily (only needed for FGA)."""
    global _descope_client
    if _descope_client is None:
        project_id = os.getenv("DESCOPE_PROJECT_ID")
        management_key = os.getenv("DESCOPE_MANAGEMENT_KEY")
        if not project_id or not management_key:
            raise RuntimeError(
                "DESCOPE_PROJECT_ID and DESCOPE_MANAGEMENT_KEY must be set "
                "to run secured queries."
            )

        from descope import DescopeClient

        _descope_client = DescopeClient(
            project_id=project_id,
            management_key=management_key,
        )
    return _descope_client



from google import genai
from google.genai import types

GEMINI_MODEL = os.getenv(
    "GEMINI_MODEL",
    "gemini-3.8-flash"
).strip()

_gemini_client = None


def get_llm_client():

    global _gemini_client

    if _gemini_client is None:

        api_key = os.getenv("GEMINI_API_KEY")

        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is missing")

        if not GEMINI_MODEL:
            raise RuntimeError("GEMINI_MODEL is missing")

        if GEMINI_MODEL.startswith("AIza"):
            raise RuntimeError(
                "GEMINI_MODEL contains an API key instead of a model name."
            )

        _gemini_client = genai.Client(
            api_key=api_key
        )

    return _gemini_client
# -----------------------------------------------------------------------------
# Document IDs and metadata
# -----------------------------------------------------------------------------

def get_doc_id(filepath: Path) -> str:
    """Return the resource ID that must match the Descope FGA resource."""
    return DOC_ID_OVERRIDES.get(filepath.name, filepath.stem)


def create_metadata(filepath: Path, file_type: str, **extra: Any) -> dict:
    """Create Chroma-compatible scalar metadata for each source document."""
    return {
        "doc_id": get_doc_id(filepath),
        "title": filepath.stem,
        "source": str(filepath.resolve()),
        "filename": filepath.name,
        "file_type": file_type,
        **extra,
    }


# -----------------------------------------------------------------------------
# 1. Load TXT and Markdown
# -----------------------------------------------------------------------------

def load_text_and_markdown(docs_path: Path) -> List[Document]:
    loader = DirectoryLoader(
        path=str(docs_path),
        glob=["**/*.txt", "**/*.md"],
        loader_cls=TextLoader,
        loader_kwargs={"encoding": "utf-8"},
        recursive=True,
        show_progress=True,
        silent_errors=False,
    )

    documents = loader.load()
    for document in documents:
        source = document.metadata.get("source")
        if not source:
            raise ValueError("Text/Markdown loader returned a document without source metadata.")
        filepath = Path(source)
        document.metadata = create_metadata(
            filepath,
            filepath.suffix.lower().lstrip("."),
        )
    return documents


# -----------------------------------------------------------------------------
# 2. Load PDF using Docling
# -----------------------------------------------------------------------------

def load_pdf(filepath: Path) -> List[Document]:
    loader = DoclingLoader(
        file_path=str(filepath),
        export_type=ExportType.MARKDOWN,
    )

    loaded_documents = loader.load()
    documents: List[Document] = []

    for loaded in loaded_documents:
        text = loaded.page_content.strip()
        if not text:
            continue

        documents.append(
            Document(
                page_content=text,
                metadata=create_metadata(filepath, "pdf"),
            )
        )

    return documents


# -----------------------------------------------------------------------------
# 3. Load Excel using openpyxl
# -----------------------------------------------------------------------------

def load_excel(filepath: Path) -> List[Document]:
    workbook = openpyxl.load_workbook(
        filepath,
        read_only=True,
        data_only=True,
    )
    documents: List[Document] = []

    try:
        for sheet in workbook.worksheets:
            rows: List[str] = []
            for row in sheet.iter_rows(values_only=True):
                cells = [str(cell).strip() for cell in row if cell is not None]
                if cells:
                    rows.append(" | ".join(cells))

            if not rows:
                continue

            documents.append(
                Document(
                    page_content="\n".join(rows),
                    metadata=create_metadata(
                        filepath,
                        "xlsx",
                        sheet_name=str(sheet.title),
                    ),
                )
            )
    finally:
        workbook.close()

    return documents


# -----------------------------------------------------------------------------
# 4. Load all supported file types from documents/
# -----------------------------------------------------------------------------

def load_documents(docs_path: Path | str = DOCUMENTS_DIR) -> List[Document]:
    docs_path = Path(docs_path)
    if not docs_path.exists() or not docs_path.is_dir():
        raise FileNotFoundError(f"Documents directory does not exist: {docs_path.resolve()}")

    files = sorted(
        path for path in docs_path.rglob("*")
        if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS
    )
    if not files:
        raise ValueError(
            f"No supported files found in {docs_path}. Supported: {sorted(SUPPORTED_EXTENSIONS)}"
        )

    logger.info("Found %d supported files in %s", len(files), docs_path.resolve())

    # DirectoryLoader handles TXT and Markdown together.
    documents = load_text_and_markdown(docs_path)

    # Use format-specific loaders for PDF and Excel.
    for filepath in files:
        extension = filepath.suffix.lower()
        if extension == ".pdf":
            logger.info("Loading PDF: %s", filepath)
            documents.extend(load_pdf(filepath))
        elif extension == ".xlsx":
            logger.info("Loading Excel: %s", filepath)
            documents.extend(load_excel(filepath))

    if not documents:
        raise ValueError("Files were found, but no readable text was extracted.")

    logger.info("Loaded %d source Document objects", len(documents))
    return documents


# -----------------------------------------------------------------------------
# 5. Split source documents into chunks
# -----------------------------------------------------------------------------

def split_documents(documents: List[Document]) -> List[Document]:
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=1500,
        chunk_overlap=200,
        add_start_index=True,
    )
    chunks = splitter.split_documents(documents)
    if not chunks:
        raise ValueError("The document splitter produced zero chunks.")

    # Ensure each chunk has the metadata required by FGA checks.
    for chunk in chunks:
        if not chunk.metadata.get("doc_id"):
            raise ValueError(
                f"Chunk is missing doc_id metadata. Metadata: {chunk.metadata}"
            )

    logger.info("Generated %d chunks", len(chunks))
    return chunks


# -----------------------------------------------------------------------------
# 6. Chroma vector store
# -----------------------------------------------------------------------------

def reset_chroma_collection() -> None:
    """Delete this demo collection before a full rebuild, if it exists."""
    CHROMA_DIR.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(path=str(CHROMA_DIR))

    existing = client.list_collections()
    existing_names = {
        item.name if hasattr(item, "name") else str(item)
        for item in existing
    }
    if COLLECTION_NAME in existing_names:
        client.delete_collection(name=COLLECTION_NAME)
        logger.info("Deleted old Chroma collection: %s", COLLECTION_NAME)


def make_chunk_ids(chunks: List[Document]) -> List[str]:
    """Create deterministic IDs, unique for each source/chunk pair."""
    counts: dict[str, int] = {}
    ids: List[str] = []

    for chunk in chunks:
        source = str(chunk.metadata.get("source", "unknown"))
        doc_id = str(chunk.metadata["doc_id"])
        index = counts.get(source, 0)
        counts[source] = index + 1

        digest = hashlib.sha256(
            f"{source}|{index}|{chunk.page_content}".encode("utf-8")
        ).hexdigest()[:20]
        ids.append(f"{doc_id}_{digest}")

    return ids


def create_vector_store(
    chunks: List[Document],
    reset_collection: bool = True,
) -> Chroma:
    global _vector_store

    CHROMA_DIR.mkdir(parents=True, exist_ok=True)
    if reset_collection:
        reset_chroma_collection()

    embeddings = get_embeddings()
    chunk_ids = make_chunk_ids(chunks)

    _vector_store = Chroma.from_documents(
        documents=chunks,
        embedding=embeddings,
        ids=chunk_ids,
        collection_name=COLLECTION_NAME,
        persist_directory=str(CHROMA_DIR),
        collection_metadata={"hnsw:space": "cosine"},
    )

    logger.info(
        "Stored %d chunks in Chroma collection '%s' (%s)",
        _vector_store._collection.count(),
        COLLECTION_NAME,
        CHROMA_DIR.resolve(),
    )
    return _vector_store


def get_vector_store() -> Chroma:
    """Open an existing persistent Chroma collection for retrieval."""
    global _vector_store
    if _vector_store is None:
        if not CHROMA_DIR.exists():
            raise RuntimeError(
                "Chroma database not found. Run the ingestion pipeline first."
            )
        _vector_store = Chroma(
            collection_name=COLLECTION_NAME,
            embedding_function=get_embeddings(),
            persist_directory=str(CHROMA_DIR),
        )

    if _vector_store._collection.count() == 0:
        raise RuntimeError(
            "The Chroma collection is empty. Run the ingestion pipeline first."
        )
    return _vector_store


def ingest_documents() -> Chroma:
    """End-to-end ingestion: load -> split -> embed -> store."""
    logger.info("Starting document ingestion from %s", DOCUMENTS_DIR.resolve())
    documents = load_documents(DOCUMENTS_DIR)
    chunks = split_documents(documents)
    return create_vector_store(chunks, reset_collection=True)


# -----------------------------------------------------------------------------
# 7. LLM answer generation
# -----------------------------------------------------------------------------

def generate_answer(context: str, question: str) -> str:

    client = get_llm_client()

    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=question,
        config=types.GenerateContentConfig(
            system_instruction=f"""
            You are a helpful enterprise document assistant.

            Answer using only the provided context.
            If the answer is not available in the context,
            say that you don't have sufficient information.

            Context:
            {context}
            """,
            temperature=0.7,
            max_output_tokens=500
        )
    )

    return response.text
# -----------------------------------------------------------------------------
# 8. Unsecured RAG (demo baseline only)
# -----------------------------------------------------------------------------

def query_rag(question: str, user_email: str = "") -> str:
    """Retrieve and answer without authorization. Demo baseline ONLY."""
    vector_store = get_vector_store()
    retrieved_docs = vector_store.similarity_search(question, k=TOP_K)

    if not retrieved_docs:
        return "No relevant documents were found."

    logger.info("Unsecured query=%r user=%s chunks=%d", question, user_email, len(retrieved_docs))
    context = "\n\n".join(doc.page_content for doc in retrieved_docs)
    return generate_answer(context, question)


# -----------------------------------------------------------------------------
# 9. Descope FGA authorization
# -----------------------------------------------------------------------------

def check_document_access(user_email: str, doc_ids: List[str]) -> Set[str]:
    """Return document IDs for which Descope confirms can_view."""
    if not user_email:
        raise ValueError("A verified user identifier is required for authorization.")
    if not doc_ids:
        return set()

    checks = [
        {
            "resource": doc_id,
            "resourceType": "doc",
            "relation": "can_view",
            "target": user_email,
            "targetType": "user",
        }
        for doc_id in doc_ids
    ]

    # Do not swallow errors and accidentally continue without a real check.
    results = get_descope_client().mgmt.fga.check(checks)
    if len(results) != len(doc_ids):
        raise RuntimeError(
            f"Descope returned {len(results)} results for {len(doc_ids)} permission checks."
        )

    authorized = {
        doc_id
        for doc_id, result in zip(doc_ids, results)
        if isinstance(result, dict) and result.get("allowed") is True
    }
    return authorized


# -----------------------------------------------------------------------------
# 10. Secured RAG
# -----------------------------------------------------------------------------

def query_rag_secured(question: str, user_email: str) -> str:
    """Retrieve candidates, authorize source documents, then call the LLM.

    IMPORTANT: user_email must come from a verified Descope session on the
    server. Do not accept an arbitrary email supplied by the browser/client.
    """
    vector_store = get_vector_store()
    retrieved_docs = vector_store.similarity_search(question, k=TOP_K)

    if not retrieved_docs:
        return "No relevant documents were found."

    # Fail early if any retrieved chunk is missing the FGA resource ID.
    for doc in retrieved_docs:
        if not doc.metadata.get("doc_id"):
            raise ValueError(
                f"Retrieved chunk is missing doc_id metadata: {doc.metadata}"
            )

    doc_ids = sorted({str(doc.metadata["doc_id"]) for doc in retrieved_docs})
    logger.info(
        "Secured query=%r user=%s candidate_documents=%s",
        question,
        user_email,
        doc_ids,
    )

    try:
        authorized_doc_ids = check_document_access(user_email, doc_ids)
    except Exception:
        logger.exception("Descope authorization check failed; denying the request")
        return "I cannot verify your document permissions right now, so I cannot answer this request."

    logger.info(
        "Descope authorized %d of %d candidate documents",
        len(authorized_doc_ids),
        len(doc_ids),
    )

    filtered_docs = [
        doc for doc in retrieved_docs
        if str(doc.metadata["doc_id"]) in authorized_doc_ids
    ]

    if not filtered_docs:
        return (
            "I don't have access to sufficient information to answer this question. "
            "You may not have permission to view the relevant documents."
        )

    # Only authorized chunk text is passed to the LLM.
    context = "\n\n".join(doc.page_content for doc in filtered_docs)

    return generate_answer(context, question)


# -----------------------------------------------------------------------------
# 11. Demo tests and menu
# -----------------------------------------------------------------------------

def test_unsecured_rag_pipeline() -> None:
    tests = [
        ("What are the current team projects and their progress?", "alice@company.com"),
        ("What is the CEO's total compensation?", "john@company.com"),
        ("What were the company's Q4 2025 financial results?", "jane@company.com"),
    ]
    for question, user_email in tests:
        print(f"\nUser: {user_email}\nQuestion: {question}")
        print("Answer:", query_rag(question, user_email))
        print("_" * 80)
    print("\nWARNING: This baseline does not enforce authorization.")


def test_secured_rag_pipeline() -> None:
    tests = [
        ("What are the current team projects and their progress?", "alice@company.com"),
        ("What is the CEO's total compensation?", "john@company.com"),
        ("What were the company's Q4 2025 financial results?", "sarah@company.com"),
        ("What is the company's remote work policy?", "john@company.com"),
    ]
    for question, user_email in tests:
        print(f"\nUser: {user_email}\nQuestion: {question}")
        print("Answer:", query_rag_secured(question, user_email))
        print("_" * 80)


def run_selected_tests() -> None:
    print("=" * 80)
    print("RAG Pipeline Demo - LangChain + ChromaDB + Descope ReBAC")
    print("=" * 80)
    print("1. Unsecured RAG baseline (demo only)")
    print("2. Secured RAG with Descope FGA")
    print("3. Both")
    print("4. Exit")

    while True:
        choice = input("Enter your choice (1-4): ").strip()
        if choice == "1":
            test_unsecured_rag_pipeline()
            return
        if choice == "2":
            test_secured_rag_pipeline()
            return
        if choice == "3":
            test_unsecured_rag_pipeline()
            test_secured_rag_pipeline()
            return
        if choice == "4":
            print("Exiting.")
            return
        print("Invalid choice. Please enter 1, 2, 3, or 4.")


def main() -> None:
    print("Starting document ingestion...")
    ingest_documents()
    print("Ingestion completed.\n")
    run_selected_tests()


if __name__ == "__main__":
    main()
