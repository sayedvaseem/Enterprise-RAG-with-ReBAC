# Secure Enterprise RAG with Descope FGA

A document question-answering system that combines retrieval-augmented generation (RAG) with fine-grained, relationship-based authorization. It loads enterprise documents, indexes their content in ChromaDB, checks access to each source document with Descope FGA, and sends only authorized text to Gemini for answer generation.

> **Project status:** Learning/demo implementation. Review the security and operational notes near the end before using this with real company data.

## Table of contents

- [Overview](#overview)
- [Features](#features)
- [Architecture](#architecture)
- [Technology stack](#technology-stack)
- [How document ingestion works](#how-document-ingestion-works)
- [How a secured question is answered](#how-a-secured-question-is-answered)
- [Metadata and document IDs](#metadata-and-document-ids)
- [Descope FGA model](#descope-fga-model)
- [Project structure](#project-structure)
- [Setup](#setup)
- [Environment variables](#environment-variables)
- [Run the project](#run-the-project)
- [Example authorization flow](#example-authorization-flow)
- [Security considerations](#security-considerations)
- [Troubleshooting](#troubleshooting)
- [Useful documentation](#useful-documentation)

## Overview

Traditional RAG retrieves text chunks that are semantically similar to a user's question. In an enterprise application, relevance alone is not enough: the user must also be permitted to see the source document.

This project adds a Descope FGA authorization check between retrieval and answer generation:

1. LangChain loads files and converts them into standard `Document` objects.
2. A text splitter divides the content into smaller chunks while preserving metadata.
3. Cohere creates an embedding for each chunk.
4. ChromaDB stores the chunk text, embedding, and metadata.
5. At question time, ChromaDB retrieves relevant chunks.
6. The application extracts their unique `doc_id` values and asks Descope FGA whether the user has the `can_view` permission on each document.
7. Unauthorized chunks are removed.
8. Gemini receives only the remaining authorized context and generates the answer.

## Features

- Loads `.pdf`, `.txt`, `.md`, and `.xlsx` files from the `documents/` directory, including nested directories.
- Uses LangChain `Document` objects and `RecursiveCharacterTextSplitter`.
- Uses Cohere embeddings for indexing and semantic retrieval.
- Persists vectors and metadata in a local ChromaDB collection.
- Stores a stable source-level `doc_id` in each chunk's metadata for authorization checks.
- Checks document-level `can_view` permissions in Descope FGA.
- Fails closed when Descope cannot verify a permission check.
- Uses Gemini for answer generation through Google's native `google-genai` SDK.
- Includes an unsecured RAG baseline for demonstrating why authorization is needed. The unsecured mode is for local comparison only.

## Architecture

### System overview

```mermaid
flowchart TD
    U[User] --> API[Python RAG application]
    API --> RET[LangChain retrieval]
    RET --> DB[(ChromaDB)]
    DB --> C[Candidate document chunks]
    C --> IDS[Extract unique doc_id values]
    IDS --> FGA[Descope FGA permission checks]
    FGA --> DEC{can_view?}
    DEC -->|Allowed| FILTER[Keep authorized chunks]
    DEC -->|Denied| DROP[Discard unauthorized chunks]
    FILTER --> CTX[Build authorized context]
    CTX --> GEM[Gemini generation]
    GEM --> ANS[Answer to user]
```

### Ingestion flow

```mermaid
flowchart TD
    FILES[documents/ folder] --> LOAD[Format-specific document loaders]
    LOAD --> DOCS[LangChain Document objects]
    DOCS --> SPLIT[RecursiveCharacterTextSplitter]
    SPLIT --> CHUNKS[Text chunks with metadata]
    CHUNKS --> EMB[Cohere embedding model]
    EMB --> STORE[LangChain Chroma integration]
    STORE --> DB[(Persistent ChromaDB collection)]
```

### Secured query flow

```mermaid
sequenceDiagram
    participant User
    participant App as Python application
    participant Chroma as ChromaDB
    participant FGA as Descope FGA
    participant Gemini

    User->>App: Ask a question
    App->>Chroma: Similarity search (top K chunks)
    Chroma-->>App: Chunks and metadata
    App->>App: Extract unique doc_id values
    App->>FGA: Batch can_view checks for user and documents
    FGA-->>App: Allowed/denied results
    App->>App: Keep only authorized chunks
    alt At least one authorized chunk
        App->>Gemini: Question + authorized context
        Gemini-->>App: Generated answer
        App-->>User: Answer
    else No authorized chunks or check failure
        App-->>User: Safe insufficient-access message
    end
```

## Technology stack

| Component | Technology | Responsibility |
|---|---|---|
| Application language | Python | Pipeline and application logic |
| Document framework | LangChain | Loaders, document objects, splitting, and vector-store integration |
| PDF extraction | Docling through `langchain-docling` | Extract PDF text and structure |
| TXT and Markdown | LangChain `DirectoryLoader` and `TextLoader` | Load plain-text files |
| Excel extraction | `openpyxl` | Read worksheet values |
| Text splitting | `RecursiveCharacterTextSplitter` | Create overlapping chunks |
| Embeddings | Cohere | Convert text and queries into vectors |
| Vector database | ChromaDB | Persist and search embeddings and metadata |
| Authorization | Descope FGA | Check document-level access using relationships |
| Answer generation | Gemini via `google-genai` | Generate answers from authorized context |
| Configuration | `python-dotenv` | Load local environment variables |

## How document ingestion works

The ingestion pipeline is responsible for preparing documents for semantic retrieval.

### 1. Load files

Files are read from `documents/`:

| Extension | Loader / parser | Notes |
|---|---|---|
| `.txt` | LangChain `TextLoader` | Reads UTF-8 text |
| `.md` | LangChain `TextLoader` | Markdown is indexed as text |
| `.pdf` | LangChain `DoclingLoader` | Exports extracted content as Markdown |
| `.xlsx` | `openpyxl` | Each non-empty worksheet is represented as a document |

All loaders produce LangChain `Document` objects with `page_content` and `metadata`.

### 2. Preserve metadata

Each source document receives metadata similar to:

```python
{
    "doc_id": "eng_specs_auth_001",
    "title": "engineering_specs",
    "source": "/absolute/path/documents/engineering_specs.pdf",
    "filename": "engineering_specs.pdf",
    "file_type": "pdf"
}
```

Excel worksheet documents also include a `sheet_name` field. The splitter carries the source metadata into the resulting chunks.

### 3. Split into chunks

The current implementation uses:

```python
RecursiveCharacterTextSplitter(
    chunk_size=1500,
    chunk_overlap=200,
    add_start_index=True,
)
```

The values are character-based splitter settings, not a guarantee of an exact token count. Adjust them to suit the content and the embedding model's input limits.

### 4. Embed and store

Cohere generates embeddings for the chunks. The LangChain Chroma integration stores the text, vectors, metadata, and chunk IDs in the `enterprise_docs` collection under `db/chrom_db/`.

The same embedding model and compatible configuration must be used when indexing documents and embedding search queries.

## How a secured question is answered

The secured query path performs these operations:

1. Search ChromaDB for the top `RAG_TOP_K` most relevant chunks.
2. Read the `doc_id` value from each chunk's metadata.
3. Deduplicate the IDs so that each source document is checked once.
4. Send a batch of `can_view` checks to Descope FGA.
5. Keep chunks whose source document is authorized.
6. Build the LLM context from those chunks only.
7. Send the question and authorized context to Gemini.

The LLM is not responsible for deciding access. Descope is the authorization decision point; Gemini only generates a response from the context supplied by the application.

## Metadata and document IDs

The `doc_id` field is the link between ChromaDB and Descope FGA.

For example, a chunk in ChromaDB might have:

```python
{
    "doc_id": "salary_data_2026",
    "filename": "salary.xlsx",
    "file_type": "xlsx",
    "sheet_name": "Employees"
}
```

The corresponding Descope resource must use exactly the same ID:

```text
resource     = salary_data_2026
resourceType = doc
relation     = can_view
```

By default, the implementation derives the ID from the filename without its extension. If the filename does not match the Descope resource ID, add an explicit mapping in `DOC_ID_OVERRIDES`:

```python
DOC_ID_OVERRIDES = {
    "engineering_specs.pdf": "eng_specs_auth_001",
    "salary.xlsx": "salary_data_2026",
}
```

Every chunk from the same source document uses the same `doc_id`, so the application can authorize the document once and filter all of its retrieved chunks consistently.

## Descope FGA model

The application expects a Descope FGA schema that defines a `doc` resource, a `user` target, and a `can_view` permission. One example model for the relationships used in this project is:

```text
model AuthZ 1.0

type user

type Team
    relation member: user

type doc
    relation owner: user
    relation shared_with: user
    relation team: Team

    permission can_view: owner | shared_with | team.member
```

This example means a user can view a document if they own it, the document is shared directly with them, or they belong to a team associated with the document.

The Python application checks the permission using the equivalent of:

```python
{
    "resource": "salary_data_2026",
    "resourceType": "doc",
    "relation": "can_view",
    "target": "mike@company.com",
    "targetType": "user",
}
```

**Important:** The schema and relationship tuples must already exist in Descope. This RAG ingestion process stores document content in ChromaDB; it does not automatically create or synchronize FGA schemas, users, teams, or relationships. Configure those separately in Descope or through your authorization setup process.

## Project structure

A typical layout is:

```text
enterprise-rag/
├── documents/                 # Source documents (keep private)
│   ├── engineering_specs.pdf
│   ├── company_policy.md
│   ├── onboarding.txt
│   └── salary.xlsx
├── db/
│   └── chrom_db/              # Persistent ChromaDB data (do not commit)
├── .venv/                     # Local Python virtual environment (do not commit)
├── .env                       # Local secrets (do not commit)
├── .env.example               # Safe environment-variable template
├── .gitignore
├── rag_pipeline.py            # Main RAG application
├── requirements.txt           # Python dependencies
└── README.md
```

## Setup

The commands below use Windows PowerShell and Python 3.12. From the project root:

### 1. Create and activate a virtual environment

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

If PowerShell blocks activation, use Command Prompt instead:

```cmd
.venv\Scripts\activate.bat
```

### 2. Upgrade packaging tools

```powershell
python -m pip install --upgrade pip setuptools wheel
```

### 3. Install dependencies

```powershell
python -m pip install -U `
  langchain-core `
  langchain-community `
  langchain-text-splitters `
  langchain-chroma `
  langchain-docling `
  langchain-cohere `
  chromadb `
  openpyxl `
  cohere `
  google-genai `
  descope `
  python-dotenv
```

If you use Docling's optional local extras, install the extra required by your chosen Docling setup:

```powershell
python -m pip install -U "langchain-docling[local]"
```

### 4. Create the documents directory

```powershell
New-Item -ItemType Directory -Force documents
```

Add the files you want to index. Nested directories are supported.

## Environment variables

Create a `.env` file in the project root. Do not commit it.

```dotenv
# Gemini answer-generation model
GEMINI_API_KEY=your_gemini_api_key
GEMINI_MODEL=your_supported_gemini_model

# Cohere embeddings
COHERE_API_KEY=your_cohere_api_key
COHERE_EMBEDDING_MODEL=embed-v5.0-pro

# Descope FGA (required for secured queries)
DESCOPE_PROJECT_ID=your_descope_project_id
DESCOPE_MANAGEMENT_KEY=your_descope_management_key

# RAG and local storage
DOCUMENTS_DIR=documents
CHROMA_DIR=db/chrom_db
CHROMA_COLLECTION=enterprise_docs
RAG_TOP_K=3
```

Use a Gemini model that is currently available to your Google AI Studio project. Model availability and names can change; check the [Gemini models documentation](https://ai.google.dev/gemini-api/docs/models). Create or manage the API key in [Google AI Studio](https://aistudio.google.com/apikey).

This README assumes the application uses the **native Gemini SDK** (`google-genai`), with `genai.Client(...)` and `client.models.generate_content(...)`. Keep the code and environment-variable names aligned: do not set `GEMINI_API_KEY` in code that still reads `OPENAI_API_KEY`, and do not pass an API key as the model name.

For a local template that can be committed, create `.env.example` with the same variable names and placeholder values, never real secrets.

## Run the project

From the activated virtual environment:

```powershell
python rag_pipeline.py
```

The demo can offer or run the unsecured baseline and the secured Descope flow, depending on the menu in your current script.

### Ingestion

The ingestion operation performs:

```text
load documents -> split documents -> create embeddings -> store in ChromaDB
```

The current demo implementation rebuilds the `enterprise_docs` collection during ingestion. That means an ingestion run can delete the existing collection and re-index the files in `documents/`. This is convenient for a small demo, but it is not an incremental production indexing strategy.

### Secured query

Use the secured query path for authorization-aware answers. In a real web application, derive the user identifier from a verified authentication session on the server. Do not trust an email or user ID supplied directly by an untrusted browser request.

## Example authorization flow

Suppose the retrieved chunks belong to these source documents:

```python
candidate_doc_ids = [
    "eng_specs_auth_001",
    "salary_data_2026",
    "hr_handbook_2026",
]
```

The application asks Descope whether the authenticated user has `can_view` on each document. If the user is permitted to view the engineering specification and HR handbook but not the salary document, only chunks from the first and third documents are included in the LLM context.

The fact that ChromaDB retrieves a chunk does not grant permission to read it. Retrieval determines relevance; FGA determines authorization.

## Security considerations

This repository is a demonstration of retrieval-time authorization. Consider the following before using it with real or confidential data:

- **Use the secured path.** The unsecured `query_rag()` baseline deliberately skips FGA checks. Keep it only for controlled demonstrations; do not expose it as a production endpoint.
- **Use trusted identity.** Obtain the user ID from a verified server-side session. Do not accept arbitrary `user_email` values from the client.
- **Fail closed.** If Descope is unavailable or a permission check errors, do not send unchecked chunks to Gemini. The secured path should deny the request when authorization cannot be verified.
- **Understand post-retrieval filtering.** This design retrieves candidate text into the backend before checking permissions. It filters the chunks before LLM generation, but backend logs, traces, debugging tools, or other processing must not expose unapproved content.
- **Consider authorized retrieval.** For larger systems, consider maintaining an authorization-aware retrieval strategy or applying trusted metadata filters before retrieval. If filtering only after top-K retrieval, the most relevant authorized chunk may not be in the candidate set.
- **Keep IDs consistent.** Every Chroma `doc_id` must match the corresponding Descope FGA resource ID exactly.
- **Protect secrets and data.** Never commit `.env`, API keys, management keys, private documents, or the local vector database. Review provider data-handling requirements before sending document text to external embedding or generation APIs.
- **Review indexing behavior.** The demo's full collection reset removes the old collection before re-indexing. Add controlled updates, deletions, backups, and concurrency handling before production use.
- **Treat retrieved text as untrusted.** Retrieved documents can contain misleading instructions. Keep system instructions separate from document text and do not allow the document contents to override application policy.
- **Check document extraction quality.** Scanned PDFs may need OCR. The Excel loader reads cached cell values; it does not calculate spreadsheet formulas.

## Troubleshooting

### `GEMINI_API_KEY` is missing

- Check that `.env` is in the project root.
- Check that the variable is spelled `GEMINI_API_KEY`.
- Ensure `load_dotenv()` runs before the client is initialized.
- Do not place the model name in the API-key variable.

### Gemini returns `400 INVALID_ARGUMENT` for the model

Check that `GEMINI_MODEL` contains a model ID, not an API key or full request URL. Verify that the model is available to your API project using the [Gemini models documentation](https://ai.google.dev/gemini-api/docs/models).

### Gemini returns `503 UNAVAILABLE`

A 503 response can indicate temporary model or service capacity issues. Retry with backoff, reduce request size if appropriate, and configure a supported fallback model if your application implements fallback handling. See [Gemini API troubleshooting](https://ai.google.dev/gemini-api/docs/troubleshooting).

### Descope denies every document

- Confirm the FGA schema includes the `doc` type and `can_view` permission.
- Confirm the required relationship tuples have been created in Descope.
- Confirm each chunk has the expected `doc_id` metadata.
- Confirm the document ID in Chroma matches the resource ID in Descope exactly.
- Confirm the user identifier matches the target identifier used in relationship tuples.

### ChromaDB collection is empty

Run the ingestion step and check that supported files exist under `documents/`. Review loader output for extraction failures and confirm that ChromaDB is using the same collection name and persistence directory during ingestion and retrieval.

### PDF text is missing

Some PDFs are scanned images rather than text-based PDFs. Use an OCR-capable document processing path for those files and verify the extracted text before indexing.

## Useful documentation

- [LangChain document loaders](https://docs.langchain.com/oss/python/integrations/document_loaders)
- [LangChain Docling loader](https://docs.langchain.com/oss/python/integrations/document_loaders/docling)
- [LangChain text splitters](https://docs.langchain.com/oss/python/integrations/splitters)
- [LangChain Chroma integration](https://docs.langchain.com/oss/python/integrations/providers/chroma)
- [Cohere embeddings](https://docs.langchain.com/oss/python/integrations/providers/cohere)
- [Chroma documentation](https://docs.trychroma.com/)
- [Google Gen AI Python SDK](https://googleapis.github.io/python-genai/)
- [Gemini models](https://ai.google.dev/gemini-api/docs/models)
- [Descope authorization](https://docs.descope.com/authorization)
- [Descope FGA relation checks](https://docs.descope.com/authorization/rebac/check-relations)

---

## License

Add your chosen license before publishing this repository. If you are not ready to select a license, leave this section out or state that all rights are reserved.
