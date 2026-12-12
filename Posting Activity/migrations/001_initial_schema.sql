-- 001_initial_schema.sql
-- Idempotent PostgreSQL schema for AI Multi-Agent Social Media Automation System
-- Follows Supabase Postgres best practices: UUID PKs, FK indexes, JSONB, RLS enabled.

CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS public.schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.workflows (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workflow_id TEXT NOT NULL UNIQUE,
    thread_id TEXT NOT NULL,
    command TEXT NOT NULL,
    selected_topic TEXT,
    workflow_status TEXT NOT NULL DEFAULT 'RUNNING',
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ,
    execution_duration DOUBLE PRECISION,
    overall_result TEXT,
    approval_status TEXT NOT NULL DEFAULT 'PENDING',
    state_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_workflows_status ON public.workflows (workflow_status);
CREATE INDEX IF NOT EXISTS idx_workflows_started_at ON public.workflows (started_at DESC);

CREATE TABLE IF NOT EXISTS public.discovered_topics (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workflow_id TEXT NOT NULL REFERENCES public.workflows (workflow_id) ON DELETE CASCADE,
    topic TEXT NOT NULL,
    article_title TEXT NOT NULL,
    source_url TEXT NOT NULL,
    source_name TEXT NOT NULL,
    published_at TIMESTAMPTZ,
    discovered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    topic_score DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    content_fingerprint TEXT NOT NULL,
    raw_snippet TEXT NOT NULL DEFAULT '',
    is_selected BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_discovered_topics_fingerprint
    ON public.discovered_topics (content_fingerprint);
CREATE INDEX IF NOT EXISTS idx_discovered_topics_workflow_id
    ON public.discovered_topics (workflow_id);
CREATE INDEX IF NOT EXISTS idx_discovered_topics_score
    ON public.discovered_topics (topic_score DESC);

CREATE TABLE IF NOT EXISTS public.research_results (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workflow_id TEXT NOT NULL REFERENCES public.workflows (workflow_id) ON DELETE CASCADE,
    topic_id UUID REFERENCES public.discovered_topics (id) ON DELETE SET NULL,
    research_summary TEXT NOT NULL,
    source_references JSONB NOT NULL DEFAULT '[]'::jsonb,
    supporting_claims JSONB NOT NULL DEFAULT '[]'::jsonb,
    research_status TEXT NOT NULL DEFAULT 'COMPLETED',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_research_results_workflow_id ON public.research_results (workflow_id);
CREATE INDEX IF NOT EXISTS idx_research_results_topic_id ON public.research_results (topic_id);

CREATE TABLE IF NOT EXISTS public.fact_checks (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workflow_id TEXT NOT NULL REFERENCES public.workflows (workflow_id) ON DELETE CASCADE,
    topic_id UUID REFERENCES public.discovered_topics (id) ON DELETE SET NULL,
    verification_status TEXT NOT NULL,
    verified_claims JSONB NOT NULL DEFAULT '[]'::jsonb,
    unsupported_claims JSONB NOT NULL DEFAULT '[]'::jsonb,
    reviewer_notes TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_fact_checks_workflow_id ON public.fact_checks (workflow_id);
CREATE INDEX IF NOT EXISTS idx_fact_checks_topic_id ON public.fact_checks (topic_id);

CREATE TABLE IF NOT EXISTS public.generated_content (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workflow_id TEXT NOT NULL REFERENCES public.workflows (workflow_id) ON DELETE CASCADE,
    topic_id UUID REFERENCES public.discovered_topics (id) ON DELETE SET NULL,
    platform TEXT NOT NULL,
    post_title TEXT NOT NULL DEFAULT '',
    post_content TEXT NOT NULL,
    hashtags JSONB NOT NULL DEFAULT '[]'::jsonb,
    image_path TEXT,
    image_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    content_fingerprint TEXT NOT NULL,
    content_status TEXT NOT NULL DEFAULT 'DRAFT',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_generated_content_wf_platform
    ON public.generated_content (workflow_id, platform);
CREATE INDEX IF NOT EXISTS idx_generated_content_topic_id
    ON public.generated_content (topic_id);

CREATE TABLE IF NOT EXISTS public.image_assets (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workflow_id TEXT NOT NULL REFERENCES public.workflows (workflow_id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    storage_backend TEXT NOT NULL DEFAULT 'local',
    file_type TEXT NOT NULL DEFAULT 'image/png',
    file_size BIGINT NOT NULL DEFAULT 0,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    generation_provider TEXT NOT NULL,
    generation_status TEXT NOT NULL,
    prompt_used TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_image_assets_workflow_id ON public.image_assets (workflow_id);

CREATE TABLE IF NOT EXISTS public.agent_execution_logs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workflow_id TEXT NOT NULL REFERENCES public.workflows (workflow_id) ON DELETE CASCADE,
    agent_name TEXT NOT NULL,
    execution_status TEXT NOT NULL,
    input_summary TEXT NOT NULL DEFAULT '',
    output_summary TEXT NOT NULL DEFAULT '',
    error_message TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ,
    execution_duration DOUBLE PRECISION
);

CREATE INDEX IF NOT EXISTS idx_agent_logs_workflow_id ON public.agent_execution_logs (workflow_id);
CREATE INDEX IF NOT EXISTS idx_agent_logs_started_at ON public.agent_execution_logs (started_at DESC);

CREATE TABLE IF NOT EXISTS public.publications (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workflow_id TEXT NOT NULL REFERENCES public.workflows (workflow_id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    content_id UUID REFERENCES public.generated_content (id) ON DELETE SET NULL,
    publication_status TEXT NOT NULL,
    external_post_id TEXT,
    publication_url TEXT,
    idempotency_key TEXT NOT NULL,
    content_fingerprint TEXT NOT NULL,
    published_at TIMESTAMPTZ,
    error_message TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_publications_wf_platform
    ON public.publications (workflow_id, platform);
CREATE UNIQUE INDEX IF NOT EXISTS uq_publications_published_fingerprint
    ON public.publications (platform, content_fingerprint)
    WHERE publication_status = 'PUBLISHED';
CREATE INDEX IF NOT EXISTS idx_publications_content_id
    ON public.publications (content_id);

CREATE TABLE IF NOT EXISTS public.email_reports (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workflow_id TEXT NOT NULL REFERENCES public.workflows (workflow_id) ON DELETE CASCADE,
    recipient TEXT NOT NULL,
    subject TEXT NOT NULL,
    report_body_text TEXT NOT NULL DEFAULT '',
    report_body_html TEXT NOT NULL DEFAULT '',
    delivery_status TEXT NOT NULL DEFAULT 'PENDING',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    sent_at TIMESTAMPTZ,
    error_message TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_email_reports_workflow_id ON public.email_reports (workflow_id);

-- Lock down public schema tables from unauthenticated PostgREST Data API access
ALTER TABLE public.schema_migrations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.workflows ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.discovered_topics ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.research_results ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.fact_checks ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.generated_content ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.image_assets ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_execution_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.publications ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.email_reports ENABLE ROW LEVEL SECURITY;
