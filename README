# 🪡 Haystack Object Store

**A highly available, replicated, and cached photo object store inspired by Facebook's Haystack paper.**

[![Python](https://img.shields.io/badge/Python-3.12-blue.svg)](https://python.org)
[![Docker](https://img.shields.io/badge/Docker-Compose-blue.svg)](https://docker.com)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-336791.svg)](https://postgresql.org)
[![Redis](https://img.shields.io/badge/Redis-7-DC382D.svg)](https://redis.io)
[![Tests](https://img.shields.io/badge/Tests-11%2F11%20Passing-success.svg)]()



## 📖 Overview

This project is a functional, fault-tolerant implementation of the architecture described in the OSDI 2010 paper *"Finding a needle in Haystack: Facebook's photo storage"*. 

The system is designed to solve the **metadata bottleneck** of traditional network file systems (like NFS). Instead of storing each photo as a separate file (which requires multiple disk seeks just to find the photo's metadata), our Store packs many photos into a single **append-only volume file**. An in-memory index maps each `photo_id` directly to its byte offset, enabling **true 1-seek + 1-read disk operations** for every photo fetch.

To ensure high availability and low latency, the system is built as a distributed network of cooperating microservices:
- **Front End**: Orchestrates routing, image resizing, and replication.
- **Directory**: A PostgreSQL-backed metadata service tracking replica locations.
- **Haystack Stores**: Two custom append-only volume stores.
- **Cache**: A Redis soft-dependency caching layer.

## 🏗️ Architecture

```mermaid
flowchart TB
    Client["Client"]
    
    subgraph Network ["Docker Network"]
        FE["Front End :8080"]
        DIR["Directory :8002"]
        PG[("PostgreSQL")]
        S1["Store 1 :8001"]
        S2["Store 2 :8003"]
        R[("Redis Cache")]
    end

    Client -->|HTTP| FE
    FE -->|Metadata| DIR
    DIR -->|SQL| PG
    FE -->|Replicate & Read| S1
    FE -->|Replicate & Read| S2
    FE -.->|Soft Dependency| R
```

## 🚀 Key Engineering Features

*   **Custom Haystack Store:** Implemented from scratch in Python. Features an append-only volume format (`vol.hay`), CRC32 validation, tombstone-based deletes, and instant crash recovery via sequential header scanning.
*   **High Availability (Replication):** Every photo upload is written to **two independent store replicas**. If one store node is killed or partitioned, the Front End transparently falls back to the surviving replica.
*   **Soft-Dependency Caching:** The system uses Redis to cache WebP bytes. If the cache node is completely killed, the system logs the failure internally but continues to serve reads directly from the Store without a single client-facing error.
*   **Modern Image Pipeline:** Uploads are decoded using Pillow and scaled into two sizes (`full` at max 800px, `thumb` at max 200px) encoded as highly efficient **WebP** images.
*   **Cache Invalidation:** Deleting a photo correctly marks it as deleted in the metadata directory, purges its bytes from the stores (via tombstones), and explicitly invalidates both the `full` and `thumb` keys from Redis.

## 🚦 Quick Start

The entire 6-node distributed system is containerized and can be started with **one command**.

### Prerequisites
- Docker and Docker Compose installed.
- Ports `8080` (Front End) available on your host machine.

### Launch the System

```bash
# Build the images and start the cluster in the background.
# The --wait flag ensures the command only returns when all nodes are healthy.
docker compose up -d --build --wait
```

### Verify System Health

```bash
curl -i http://localhost:8080/healthz
# Expected: HTTP/1.1 200 OK
```

### Upload a Photo

```bash
curl -X POST --data-binary @your_photo.jpg \
     -H "Content-Type: image/jpeg" \
     http://localhost:8080/photos
# Expected: 201 Created {"id":"<generated-id>"}
```

### Read the Photo (Full & Thumbnail)

```bash
# Fetch the full 800px WebP
curl -o full.webp "http://localhost:8080/photos/<generated-id>?size=full"

# Fetch the 200px thumbnail WebP
curl -o thumb.webp "http://localhost:8080/photos/<generated-id>?size=thumb"
```

### Delete the Photo

```bash
curl -X DELETE "http://localhost:8080/photos/<generated-id>"
# Expected: 204 No Content
```

## 🧪 Testing & Fault Tolerance

The system was validated using the provided `haystack_check.py` black-box test suite. The script simulates real distributed failures and confirms the system handles them gracefully.

Run the grader against the running cluster:

```bash
python3 scripts/haystack_check.py --base http://localhost:8080 \
    --stores store1,store2 --cache cache1 \
    --network haystack-lab_haystack_net \
    --json result.json
```

### Test Results

| Check | Status | Description |
| :--- | :---: | :--- |
| Health | ✅ | `/healthz` returns 200 |
| Upload & Read | ✅ | Full and thumb bytes match upload |
| Unknown ID | ✅ | Returns 404 |
| Bulk Upload | ✅ | 50 photos uploaded, unique IDs, identical re-reads |
| Cache Hits | ✅ | Repeat reads raise `haystack_cache_hits_total` |
| Concurrent Reads | ✅ | 200 reads over 16 threads (p50 3ms, p99 1010ms) |
| Delete (Warm Cache) | ✅ | Both sizes return 404 after cache warmup and delete |
| **Kill One Store** | ✅ | Reads continue from the other replica; rejoins successfully |
| **Restart All Stores** | ✅ | `rebuild_index` scans volumes; deleted photos stay deleted |
| **Kill Cache** | ✅ | Reads fall through to the store with no client errors |
| **Partition One Store** | ✅ | Network disconnected node; reads survive via replica |

> **Note on p99 latency:** The `ThreadingHTTPServer` defaults to a listen backlog of 5. Under 16-thread concurrency, the 99th percentile spikes to ~1 second due to connection queuing. The median (p50) remains a fast 3ms. (See the report for a detailed trade-off analysis).

## 📊 Metrics

The Front End exposes standard Prometheus metrics at `/metrics`:
- `haystack_cache_hits_total`
- `haystack_cache_misses_total`
- `haystack_cache_hit_ratio`
- `haystack_cache_available` (1 if Redis is reachable, 0 otherwise)

## 📂 Project Structure

```text
.
├── docker-compose.yml       # Orchestrates the 6-node cluster
├── haystack.env             # Environment variables for the deployment
├── report.html              # Detailed design doc, trade-offs, and Mermaid diagrams
├── directory/               # Postgres metadata API
│   ├── directory.py
│   ├── Dockerfile
│   └── init.sql
├── frontend/                # Orchestrator, WebP pipeline, Redis client
│   ├── frontend.py
│   └── Dockerfile
├── scripts/                 # Grader and test utilities
│   └── haystack_check.py
└── store/                   # Custom append-only volume store
    ├── haystack_store.py
    ├── server.py
    └── Dockerfile
```
