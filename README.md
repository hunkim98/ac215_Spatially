# Spatially Project

This is a project that will leverage LLM to create a spatially intelligent agent that can help real estate decisions.

## Documentation

Comprehensive documentation is available in the [`docs/`](./docs/) directory:

- **[Application Design Document](./docs/application_design.md)**: System architecture, technical design, and code organization
- **[Data Versioning](./docs/data_versioning.md)**: GCS-based data versioning methodology and usage instructions
- **[Model Fine-Tuning](./docs/model_fine_tuning.md)**: NER model training process, results, and deployment strategy

## Quick Links

- [Backend API README](./backend/README.md): Setup and usage instructions for the FastAPI backend
- [Cloud Run Deployment Guide](./workflow/deploy/cloudrun/README.md): Deploy services to Google Cloud Run (NER, etc.)
- [Census Data Collector README](./data/collector/census/README.md): Census data collection documentation
- [Zoning Ordinance Collector README](./data/collector/zoning_ordinance/README.md): Zoning ordinance collection documentation
- [Zoning Codes Collector README](./data/collector/zoning_codes/README.md): Zoning codes collection documentation

## Database Schema

```mermaid
%% Enum: topic
%% Values:
%% - DEMOGRAPHICS
%% - HOUSEHOLD_COMPOSITION
%% - HOUSING_STOCK
%% - HOUSING_FINANCIALS
%% - HOUSING_TENURE_OCCUPANCY
%% - HOUSING_COST_BURDEN
%% - HOUSING_AGE_CONDITION
%% - VACANCY
%% - INCOME
%% - POVERTY
%% - EMPLOYMENT
%% - INDUSTRY
%% - TRANSPORTATION
%% - GEOGRAPHIC_MOBILITY
%% - EDUCATION

erDiagram
    cities ||--o{ zoning_maps : "has many"
    cities ||--o{ zoning_codes : "has many"
    cities ||--o{ zoning_ordinance_embed : "has many"
    cities ||--o{ development_plans_embed : "has many"
    cities ||--o{ census_tracts : "has many"
    census_tracts ||--o{ ACS_VALUE : "has measurements"
    ACS_TABLE ||--o{ ACS_VARIABLE : "defines variables"
    ACS_VARIABLE ||--o{ ACS_VALUE : "provides variable metadata"

    cities {
        int id PK
        varchar name "Unique city identifier"
        varchar display_name "Human-readable name"
        varchar state "State code"
        timestamp created_at
        timestamp updated_at
    }

    census_tracts {
        varchar geoid PK "Geo identifier"
        int city_id FK "References cities(id)"
        geometry geom "PostGIS geometry"
        timestamp created_at
    }

    ACS_TABLE {
        string acs_table_id PK
        string title
        topic topic
        string description
    }

    ACS_VARIABLE {
        int id PK
        string acs_table_id FK
        string name
    }

    ACS_VALUE {
        int acs_value_id PK
        string geoid FK
        int variable_id FK
        int year
        float value
    }

    zoning_maps {
        int id PK
        int city_id FK "References cities(id)"
        varchar code "Zoning code (e.g. RS1)"
        varchar article "Zoning article"
        varchar usage "Zoning usage"
        geometry geom "PostGIS geometry"
        timestamp created_at
    }

    zoning_codes {
        int id PK
        int city_id FK "References cities(id)"
        varchar zone_code "Zone code identifier (e.g. R-1, B-2)"
        varchar zone_subtype "Zone name (e.g. Single Family Residential)"
        decimal area_acres "Area covered in acres"
        text description "Full description of the zone"
        timestamp created_at
    }

    zoning_ordinance_embed {
        int id PK
        int city_id FK "References cities(id)"
        text chunk_hash "SHA256 hash for deduplication (unique)"
        text text_chunk "Zoning ordinance text chunk"
        varchar document_title "Title of the zoning ordinance"
        varchar document_subtitle "Subtitle of the zoning ordinance"
        text[] zoning_codes "Zoning codes mentioned in text"
        vector(768) embedding "Vector(768) for semantic search"
        jsonb metadata "Flexible metadata (source_url, tokens, etc.)"
        timestamp created_at
    }

    development_plans_embed {
        int id PK
        int city_id FK "References cities(id)"
        text chunk_hash "SHA256 hash for deduplication (unique)"
        text text_chunk "Development plans text chunk"
        varchar project_name "e.g. 100 Hood Park Drive"
        varchar file_name "e.g. Letter_of_Intent__LOI"
        text[] zoning_codes "Zoning codes mentioned in text (extracted by the NER model)"
        vector(768) embedding "Embedding vector for semantic search"
        text[] article_reference "Articles referenced by the text (extracted by the NER model)"
        text location_context "Contextual details about a site (extracted by the NER model)"
        jsonb metadata "Flexible metadata (source_url, land_area, etc.)"
        timestamp created_at
    }
```

> **Note:** The `census_data` table schema is a placeholder. Please define the appropriate fields based on the census data requirements (e.g., demographics, housing statistics, economic indicators, etc.).

### Quick Start

```bash
docker compose -f docker-compose.yml up
```

If you only want to run the collector, you can run the following command

```bash
docker compose -f docker-compose.yml run --rm collector
```

If you only want to run the label studio, you can run the following command

```bash
docker compose -f docker-compose.yml run --rm label-studio
```

## References

1. NYC Zoning Webmap: https://zola.planning.nyc.gov/l/zoning-district/C5-P?search=false
2. ReZone (Keep in track of zoning changes): https://www.re-zone.ai/
3. TryMappr (Interactive zoning map): https://trymappr.com/


Introduction
Why are some neighborhoods full of high-rise towers while others are lined with low-rise homes? The answer lies in zoning ordinances — the legal rules that determine how land can be used and what can be built. These ordinances have a profound impact on the built environment. A familiar example is Boston’s Back Bay. Its iconic low-rise streetscape exists largely because the area is zoned H-3–65, capping building height at 65 feet.

Press enter or click to view image in full size

Boston’s Back Bay is a classic example of how zoning ordinances shape the built environment — its low-rise landscape results from strict height regulations.
Despite their importance, zoning ordinances are notoriously difficult to work with. Many exceed 1,000 pages, use dense legal language, and are updated frequently. This creates challenges for both developers, who must navigate the regulations, and government officials, who rely on these rules to make informed decisions.

Press enter or click to view image in full size

Los Angeles zoning ordinance is around 1700 pages long and is difficult to navigate
Given that zoning ordinances are:

large in size
frequently updated
structurally complex
they present an ideal use case for AI Operations, the focus of Harvard’s AC215. Our team chose zoning as our domain of intervention for this reason.

Press enter or click to view image in full size

Our interface allows users to query zoning information and development plans
Problem Statement
Our goal is to provide governments with an automated pipeline that collects zoning ordinances, zoning maps, census data, and development plans; processes them; and ultimately deploys an LLM-based RAG system that allows users to query any zoning-related information.

We selected governments as the target audience because, ideally, municipalities themselves should be able to deploy such systems and make zoning information accessible to their residents.

Data Collection and Processing
Our project integrates five main datasets:

Zoning ordinances
Zoning maps
Census data
Census-tract boundaries
Development plans
We added data beyond the zoning ordinance for two reasons:

To provide context that helps the LLM interpret zoning language
To support questions about development activity and economic conditions in a city
What’s with the development plans?
Zoning maps and census data are expected sources, but development plans are less obvious. As we reviewed the ordinance text, we noticed that many zoning descriptions depend heavily on local context. For example, Boston’s Article 26, Section 1 describes the S2 Main Street Mixed Use district:

“S2 buildings can fill the width of the lot to help create a continuous and active main street… [and] include requirements for Outdoor Amenity Space and a maximum for the blank wall of a facade.”

However, terms like continuous and active main street or blank wall maximums are vague without real-world examples. Development plans provide that missing context by showing how developers interpret zoning rules in practice.

How did we collect data?
Since our project is based in Boston, we began with the Boston Planning & Development Agency (BPDA), which offers extensive public records. We built a scraper for BPDA development plans using their online archive.

Press enter or click to view image in full size

Boston Planning & Development Agency Development Plans for Article 80
Next, we built a collector for zoning ordinances. Many U.S. municipalities store their codes on Municode, so we built a scraper for Municode as well and used it to collect Boston and Cambridge ordinances.

Press enter or click to view image in full size

Municode Platform for Boston Zoning Ordinances
For zoning maps and census-tract maps, we tapped into city GIS systems, most of which use ArcGIS Feature Server. We built a general-purpose collector that takes only a resource URL as input.

Press enter or click to view image in full size

Boston Zoning Maps published through arcgis
For census data, we used the U.S. Census Bureau API. Because we collected many ACS tables (income, demographics, employment, housing, transportation), we needed a schema that could grow without redesign. We created three core tables:

ACS_TABLE — groups variables into topical categories
ACS_VARIABLE — stores variable identifiers (e.g., median income)
ACS_VALUE — stores the actual measurements
This structure allows new ACS datasets to be added seamlessly.

Press enter or click to view image in full size

Census Data Table Structure
How did we process collected data?
Zoning ordinances and development plans needed to be vectorized for retrieval. We used Google Vertex AI for embeddings. Zoning ordinances come with clean metadata (articles, sections), but development plans are unstructured and vary across developers.

To use metadata filtering in the vector DB, we needed structured fields — so we fine-tuned a Named Entity Recognition (NER) model to extract metadata automatically from development plans.

Model Fine-Tuning
We fine-tuned a customized NER model based on legal-bert-base-uncased. We collected ~1,400 development plans from the BPDA and manually annotated them using Label Studio.

Press enter or click to view image in full size

Labelling entities in development plans using Label Studio
We initially targeted entities such as:

Construction details
Property usage
Zoning district
Zoning relief
Article references
Expected impact
Location context
However, early results showed poor accuracy due to a severe imbalance: most tokens had no label (O). To fix this, we applied three strategies:

Become a member
1. Downsampling
Only ~35% of chunks contained any entities. We downsampled non-entity chunks, shifting the distribution from 35/65 to 78/22.

2. Stratified training/validation splits
We created splits that guaranteed representation for rare entity types.

3. Class-weighted loss
We assigned weight 0.1 to the “O” label and 1.0 to all entity labels to reduce bias toward predicting “O”.

Outcome
Before improvements, the model predicted 100% O labels with >98% confidence.

After improvements:

Only 55.56% of tokens were O
44.44% were valid entity labels
The model produced consistent B-/I-tag patterns
Confidence scores became reasonable (20–50%)
Press enter or click to view image in full size

Wandb Results after improvements
Retrieval-Augmented Generation (RAG)
The core of our application is the RAG layer, which connects a user’s question to the relevant legal text and development history. Instead of asking an LLM to hallucinate zoning rules, we wanted it to act as an intelligent interface over the official documents.

How retrieval works
Retrieving the right answer from thousands of pages requires balancing two things: guaranteeing precision and understanding meaning. So, we built a two-stage retrieval process:

Metadata Filtering (Speed & Precision): Before searching for text, we strictly filter the database using the structured data we extracted earlier (City, Zoning District, NER tags). This instantly discards 99% of irrelevant documents.
Vector Search (Semantic Understanding): Within that highly relevant slice, we use Google Vertex AI embeddings to find the specific paragraphs that match the user’s intent.
This combination ensures that when a user asks about “setbacks in the S-3 district,” the system is fast because it ignores the rest of the city, and accurate because it only retrieves rules that legally apply.

Press enter or click to view image in full size

Vector DB With Metadata Filtering
Infrastructure and Deployment
We built both the backend and frontend to deliver a production-ready application. The diagram below illustrates our end-to-end architecture — from data ingestion and processing, to model fine-tuning, vector storage, and the deployment of LLM-powered agents accessible through a Next.js frontend.

Press enter or click to view image in full size

Overall Architecture of Spatially
Backend & Database
PostgreSQL + PostGIS for spatial queries
pgvector for embeddings
Backend deployed on Google Kubernetes Engine (GKE)
Horizontal Pod Autoscaler: scales from 1 → 4 pods based on load
Custom domain via GoDaddy + Nginx Ingress + ExternalDNS
We intentionally avoided Pulumi or cloud-specific deployment tools so governments could more easily adopt the repository.

Press enter or click to view image in full size

Using Github workflows to deploy the backend to GKE using kubectl
Frontend
We used Next.js, allowing zoning map data to be pre-rendered for performance. Deployment on Vercel was straightforward.

Features
Our deployed application begins with a list of cities instead of a single combined map. This design choice:

Matches real user behavior — people usually have a specific municipality in mind
Avoids the heavy rendering cost of loading all zoning maps simultaneously
Press enter or click to view image in full size

City Page showing available cities
Because end-users such as developers and city officials care deeply about accuracy, the interface privileges document sources. The left panel highlights source documents, while the chat UI appears as a minimal floating panel.

Press enter or click to view image in full size

User Interface showing the response for height limits question on zoning 3
Users can query:

Zoning information
Census data
Development plans
We implemented two main agents:

1. City Data Agent
Handles general questions about development trends, zoning policies, and demographics.

Press enter or click to view image in full size

City Data Agent showing the response for development trends question
2. Location Data Agent
Handles spatial queries — for example, zoning at a particular address or parcel.

Press enter or click to view image in full size

Location Data Agent showing the response for zoning information question at a specific location
A Smart Data Agent routes requests between these two based on the user’s query type.

Press enter or click to view image in full size

Smart Data Agent routing requests between City Data Agent and Location Data Agent based on the user’s query type
Reflections
What We Learned from Experts
Throughout the project, we spoke with government officials and real estate developers to ground our work in real needs. These conversations shaped key design decisions.

Phillip Smith (Oxford Properties Group) suggested integrating development plans — something we hadn’t initially considered. He explained that developers routinely study past proposals to understand how zoning rules are actually interpreted. This insight led us to build the BPDA scraper and fine-tune our NER model for metadata extraction.

Will Cohen, a GIS specialist for the City of Boston, emphasized the importance of showing document sources explicitly. For government officials, trust comes from traceability. This feedback shaped our UI: the left panel highlights source documents, while the chat remains a minimal floating panel.

Limitations We Discovered
Both experts — and our own testing — confirmed that LLMs still struggle with:

Nuanced legal language — Zoning ordinances are written by lawyers over decades, with context-dependent terms that resist simple retrieval
Spatial reasoning — Questions like “Can I build a 6-story building here?” require understanding setbacks, overlays, and adjacent zones simultaneously
A well-designed RAG system can surface relevant passages, but it cannot fully replace human interpretation. We learned to be honest about this boundary.

What This Project Taught Us
Building Spatially was an exercise in bridging domains: legal text, geospatial data, urban planning, and machine learning. The hardest part wasn’t any single technical challenge — it was designing a system flexible enough to accommodate messy, real-world data while remaining simple enough for municipalities to adopt.

We hope this project serves as a foundation others can build upon. The collectors, processors, and agents are modular by design. If even one city finds this useful, we’ll consider it a success.
