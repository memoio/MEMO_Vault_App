import { pickLocale } from "./i18n";
import { gatewayBaseUrl, gatewayFetch, getGatewaySpaceId } from "./ownerSession";
import type {
  CandidateChanges,
  CandidateEvidence,
  ExternalUsePolicy,
  ExtractionResult,
  ImportBatch,
  ImportPreview,
  LibraryEvidence,
  LibraryListResult,
  LibraryMemory,
  LibraryMemoryDetail,
  LibraryProjectCount,
  LibraryStatus,
  ManualCandidateInput,
  PackExport,
  PackExportRequest,
  PackPreview,
  PackPreviewRequest,
  ProjectSpace,
  ReviewCandidate,
  SourceConversation,
  VaultHealth,
} from "./api";
import type {
  AuditRow,
  FixedDraft,
  GatewayGrantPage,
  GatewayOperation,
  GatewayStatus,
  Grant,
  GrantInput,
} from "./gatewayApi";

type JsonRecord = Record<string, unknown>;

const JSON_HEADERS = { "Content-Type": "application/json" };

function isRecord(value: unknown): value is JsonRecord {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function stringArray(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
}

function extractGatewayError(payload: unknown, status: number): string {
  if (isRecord(payload)) {
    const detail = payload.detail;
    if (typeof detail === "string" && detail.trim()) return detail;
    if (isRecord(detail)) {
      const message = typeof detail.message === "string" ? detail.message : "";
      const code = typeof detail.code === "string" ? detail.code : "";
      if (message || code) return code ? `${code}: ${message}` : message;
    }
    const message = typeof payload.message === "string" ? payload.message : "";
    const code = typeof payload.code === "string" ? payload.code : "";
    if (message || code) return code ? `${code}: ${message}` : message;
    if (typeof payload.error === "string" && payload.error.trim()) return payload.error;
  }
  return pickLocale(`Gateway 请求失败（HTTP ${status}）`, `Gateway request failed (HTTP ${status})`);
}

async function requestGateway(path: string, init: RequestInit = {}): Promise<{ response: Response; payload: unknown }> {
  const response = await gatewayFetch(path, init);
  const contentType = response.headers.get("content-type") ?? "";
  let payload: unknown = null;
  if (contentType.includes("json")) {
    payload = await response.json().catch(() => null);
  }
  if (response.status === 401 && typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent("vault-session-expired"));
  }
  if (!response.ok) {
    throw new Error(extractGatewayError(payload, response.status));
  }
  return { response, payload };
}

async function gatewayData<T>(path: string, init: RequestInit = {}): Promise<T> {
  const { payload } = await requestGateway(path, init);
  if (isRecord(payload) && "data" in payload) {
    return payload.data as T;
  }
  return payload as T;
}

function requireSpaceId(): string {
  const spaceId = getGatewaySpaceId();
  if (!spaceId) {
    throw new Error(
      pickLocale(
        "Gateway 当前账号没有可访问的记忆空间，请先在 Gateway 创建或选择空间。",
        "No accessible Gateway memory space for this account. Create or select a space in Gateway first.",
      ),
    );
  }
  return spaceId;
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// --- Health / Spaces / Projects ---

export async function gatewayGetHealth(): Promise<VaultHealth> {
  const data = await gatewayData<JsonRecord>("/v1/vault/status");
  const status = isRecord(data) && isRecord(data.data) ? data.data : data;
  const healthy = status.healthy === true;
  return {
    status: "ok",
    everos_base_url: gatewayBaseUrl(),
    everos_status: healthy ? "online" : "offline",
    everos_checked_at: null,
    data_dir: "",
    app_id: "Gateway",
    user_id: "",
    agent_id: "",
    max_import_bytes: 16 * 1024 * 1024,
    max_archive_unpacked_bytes: 50 * 1024 * 1024,
    max_archive_files: 100,
    max_archive_compression_ratio: 100,
    features: {},
  };
}

interface GatewayProjectItem {
  project_id: string;
  parent_project_id: string | null;
  name: string;
  description: string;
}

function mapProjects(items: GatewayProjectItem[]): ProjectSpace[] {
  const byId = new Map(items.map((item) => [item.project_id, item]));
  const resolvePath = (project: GatewayProjectItem, guard = 0): { fullPath: string; depth: number } => {
    const parentId = project.parent_project_id;
    const parent = parentId && guard < 32 ? byId.get(parentId) : undefined;
    if (!parent) return { fullPath: `/${project.name}`, depth: 0 };
    const parentPath = resolvePath(parent, guard + 1);
    return { fullPath: `${parentPath.fullPath}/${project.name}`, depth: parentPath.depth + 1 };
  };
  return items.map((item) => {
    const { fullPath, depth } = resolvePath(item);
    return {
      project_id: item.project_id,
      name: item.name,
      parent_project_id: item.parent_project_id,
      description: item.description,
      full_path: fullPath,
      depth,
    };
  });
}

async function fetchGatewayProjects(): Promise<{ projects: ProjectSpace[]; items: GatewayProjectItem[] }> {
  const spaceId = requireSpaceId();
  const collected: GatewayProjectItem[] = [];
  let cursor = "";
  for (let page = 0; page < 20; page += 1) {
    const params = new URLSearchParams({ space_id: spaceId, limit: "100" });
    if (cursor) params.set("cursor", cursor);
    const data = await gatewayData<{ items?: unknown[]; next_cursor?: string | null }>(
      `/v1/vault/plugin/projects?${params.toString()}`,
    );
    for (const raw of data.items ?? []) {
      if (!isRecord(raw) || typeof raw.project_id !== "string" || !raw.project_id) continue;
      collected.push({
        project_id: raw.project_id,
        parent_project_id: typeof raw.parent_project_id === "string" ? raw.parent_project_id : null,
        name: typeof raw.name === "string" ? raw.name : raw.project_id,
        description: typeof raw.description === "string" ? raw.description : "",
      });
    }
    cursor = typeof data.next_cursor === "string" ? data.next_cursor : "";
    if (!cursor) break;
  }
  return { projects: mapProjects(collected), items: collected };
}

export async function gatewayGetProjects(): Promise<ProjectSpace[]> {
  return (await fetchGatewayProjects()).projects;
}

export async function gatewayCreateProject(
  name: string,
  parentProjectId: string | null,
  description: string,
): Promise<ProjectSpace> {
  const spaceId = requireSpaceId();
  const data = await gatewayData<JsonRecord>("/v1/vault/plugin/projects", {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({
      space_id: spaceId,
      name,
      parent_project_id: parentProjectId,
      description,
    }),
  });
  const projectId = typeof data.project_id === "string" ? data.project_id : "";
  const projectName = typeof data.name === "string" ? data.name : name;
  return {
    project_id: projectId,
    name: projectName,
    parent_project_id: typeof data.parent_project_id === "string" ? data.parent_project_id : parentProjectId,
    description: typeof data.description === "string" ? data.description : description,
    full_path: `/${projectName}`,
    depth: 0,
  };
}

// --- Memory Library ---

function mapMemorySummary(raw: JsonRecord, fallbackProjectId: string): LibraryMemory {
  const memoryId = String(raw.memory_id ?? raw.id ?? "");
  const projectId = typeof raw.project_id === "string" ? raw.project_id : fallbackProjectId;
  return {
    id: memoryId,
    everos_memory_id: typeof raw.everos_memory_id === "string" ? raw.everos_memory_id : memoryId,
    project_id: projectId,
    namespace: typeof raw.namespace === "string" ? raw.namespace : projectId,
    kind: typeof raw.kind === "string" ? raw.kind : "fact",
    memory_type: (raw.memory_type === "episode" || raw.memory_type === "profile" ? raw.memory_type : "atomic_fact"),
    content_preview: typeof raw.content_preview === "string" ? raw.content_preview : "",
    timestamp: typeof raw.timestamp === "string" ? raw.timestamp : "",
    external_use: (raw.external_use === "allow" || raw.external_use === "deny" ? raw.external_use : "ask"),
    status: raw.status === "expired" ? "expired" : "valid",
    lifecycle_status: (raw.lifecycle_status === "withdrawn" || raw.lifecycle_status === "deleted" ? raw.lifecycle_status : "active"),
    revision: typeof raw.revision === "number" ? raw.revision : 1,
    evidence_kind: typeof raw.evidence_kind === "string" ? raw.evidence_kind : "",
    valid_until: typeof raw.valid_until === "string" ? raw.valid_until : null,
  };
}

function mapMemoryEvidence(raw: unknown): LibraryEvidence[] {
  if (!Array.isArray(raw)) return [];
  return raw.flatMap((entry) => {
    if (!isRecord(entry)) return [];
    return [{
      filename: typeof entry.filename === "string" ? entry.filename : "",
      message_id: typeof entry.message_id === "string" ? entry.message_id : "",
      role: typeof entry.role === "string" ? entry.role : "",
      timestamp_ms: typeof entry.timestamp_ms === "number" ? entry.timestamp_ms : null,
      quote: typeof entry.quote === "string" ? entry.quote : "",
      available: entry.available === true,
      archive_status: (
        entry.archive_status === "available" || entry.archive_status === "hash_mismatch" || entry.archive_status === "hash_unavailable"
          ? entry.archive_status
          : "missing"
      ),
      excerpt_matched: entry.excerpt_matched === true,
    }];
  });
}

function mapMemoryDetail(raw: JsonRecord, fallbackProjectId: string, memoryId: string): LibraryMemoryDetail {
  const summary = mapMemorySummary(raw, fallbackProjectId);
  if (!summary.id) summary.id = memoryId;
  if (!summary.everos_memory_id) summary.everos_memory_id = memoryId;
  const evidence = mapMemoryEvidence(raw.evidence);
  return {
    ...summary,
    content: typeof raw.content === "string" ? raw.content : "",
    metadata: isRecord(raw.metadata) ? raw.metadata : {},
    evidence,
    evidence_available: typeof raw.evidence_available === "boolean" ? raw.evidence_available : evidence.some((item) => item.available),
    source_segment: null,
    lifecycle_note: typeof raw.lifecycle_note === "string" ? raw.lifecycle_note : null,
  };
}

export async function gatewayGetMemoryLibrarySummary(): Promise<LibraryProjectCount[]> {
  const { projects } = await fetchGatewayProjects();
  const counts = await Promise.all(projects.map(async (project) => {
    const params = new URLSearchParams({
      space_id: requireSpaceId(),
      project_id: project.project_id,
      status: "valid",
      limit: "1",
    });
    const data = await gatewayData<JsonRecord>(`/v1/vault/memories?${params.toString()}`);
    return {
      project_id: project.project_id,
      name: project.name,
      visible_valid_count: Number(data.visible_total ?? 0),
      syncing_count: Number(data.syncing_count ?? 0),
    };
  }));
  return counts;
}

export async function gatewayGetLibraryMemories(
  projectId: string,
  query: string,
  status: LibraryStatus,
): Promise<LibraryListResult> {
  const spaceId = requireSpaceId();
  const memories: LibraryMemory[] = [];
  let visibleTotal = 0;
  let cursor = "";
  for (let page = 0; page < 20; page += 1) {
    const params = new URLSearchParams({
      space_id: spaceId,
      project_id: projectId,
      status,
      limit: "100",
    });
    if (query.trim()) params.set("q", query.trim());
    if (cursor) params.set("cursor", cursor);
    const data = await gatewayData<JsonRecord>(`/v1/vault/memories?${params.toString()}`);
    const items = Array.isArray(data.items) ? data.items : [];
    for (const raw of items) {
      if (isRecord(raw)) memories.push(mapMemorySummary(raw, projectId));
    }
    if (typeof data.visible_total === "number") visibleTotal = data.visible_total;
    cursor = typeof data.next_cursor === "string" ? data.next_cursor : "";
    if (!cursor) break;
  }
  return {
    memories,
    visible_total: visibleTotal || memories.length,
    missing_index_ids: [],
  };
}

export async function gatewayGetLibraryMemory(
  projectId: string,
  memoryId: string,
): Promise<LibraryMemoryDetail> {
  const params = new URLSearchParams({ space_id: requireSpaceId(), project_id: projectId });
  const data = await gatewayData<JsonRecord>(
    `/v1/vault/memories/${encodeURIComponent(memoryId)}?${params.toString()}`,
  );
  return mapMemoryDetail(data, projectId, memoryId);
}

export async function gatewayCorrectLibraryMemory(
  projectId: string,
  memory: LibraryMemory,
  content: string,
  externalUse: ExternalUsePolicy,
  note: string,
): Promise<LibraryMemoryDetail> {
  const data = await gatewayData<JsonRecord>(
    `/v1/vault/memories/${encodeURIComponent(memory.id)}`,
    {
      method: "PATCH",
      headers: JSON_HEADERS,
      body: JSON.stringify({
        space_id: requireSpaceId(),
        project_id: projectId,
        revision: memory.revision,
        content,
        external_use: externalUse,
        note: note.trim() || null,
      }),
    },
  );
  return mapMemoryDetail(data, projectId, memory.id);
}

export async function gatewayWithdrawLibraryMemory(
  projectId: string,
  memory: LibraryMemory,
): Promise<LibraryMemoryDetail> {
  const data = await gatewayData<JsonRecord>(
    `/v1/vault/memories/${encodeURIComponent(memory.id)}/withdraw`,
    {
      method: "POST",
      headers: JSON_HEADERS,
      body: JSON.stringify({
        space_id: requireSpaceId(),
        project_id: projectId,
        revision: memory.revision,
      }),
    },
  );
  return mapMemoryDetail(data, projectId, memory.id);
}

export async function gatewayDeleteLibraryMemory(
  projectId: string,
  memory: LibraryMemory,
): Promise<LibraryMemoryDetail> {
  const data = await gatewayData<JsonRecord>(
    `/v1/vault/memories/${encodeURIComponent(memory.id)}`,
    {
      method: "DELETE",
      headers: JSON_HEADERS,
      body: JSON.stringify({
        space_id: requireSpaceId(),
        project_id: projectId,
        revision: memory.revision,
      }),
    },
  );
  return mapMemoryDetail(data, projectId, memory.id);
}

// --- Candidates ---

const candidateEvidenceCache = new Map<string, { batchId: string; filename: string; quotes: Map<string, string> }>();

function mapCandidate(raw: JsonRecord): ReviewCandidate {
  const candidateId = String(raw.candidate_id ?? raw.id ?? "");
  const projectId = typeof raw.project_id === "string" ? raw.project_id : "";
  const evidenceEntries = Array.isArray(raw.evidence) ? raw.evidence : [];
  const quotes = new Map<string, string>();
  const evidence: CandidateEvidence[] = [];
  for (const entry of evidenceEntries) {
    if (!isRecord(entry)) continue;
    const messageId = typeof entry.message_id === "string" ? entry.message_id : "";
    if (!messageId) continue;
    if (typeof entry.quote === "string") quotes.set(messageId, entry.quote);
    evidence.push({
      message_id: messageId,
      conversation_id: typeof entry.conversation_id === "string" ? entry.conversation_id : null,
      role: typeof entry.role === "string" ? entry.role : "user",
      timestamp_ms: typeof entry.timestamp_ms === "number" ? entry.timestamp_ms : null,
    });
  }
  const rawOrigin = raw.origin;
  const origin: ReviewCandidate["origin"] = rawOrigin === "agent" || rawOrigin === "manual" ? rawOrigin : "import";
  const rawEvidenceStatus = raw.evidence_status;
  const evidenceStatus: ReviewCandidate["evidence_status"] = (
    rawEvidenceStatus === "valid" || rawEvidenceStatus === "mismatch" || rawEvidenceStatus === "not_required"
      ? rawEvidenceStatus
      : "missing"
  );
  const rawStatus = String(raw.status ?? "pending");
  const status: ReviewCandidate["status"] = (
    rawStatus === "publishing" || rawStatus === "confirmed" || rawStatus === "rejected" ? rawStatus : "pending"
  );
  const validityDays: ReviewCandidate["validity_days"] = raw.validity_days === 30 || raw.validity_days === 90 ? raw.validity_days : null;
  const kind = typeof raw.kind === "string" ? raw.kind : "fact";
  const candidate: ReviewCandidate = {
    id: candidateId,
    batch_id: typeof raw.batch_id === "string" ? raw.batch_id : "",
    filename: typeof raw.filename === "string" ? raw.filename : "",
    project_id: projectId,
    namespace: projectId,
    kind: (["preference", "fact", "decision", "todo", "episode", "profile"].includes(kind) ? kind : "fact") as ReviewCandidate["kind"],
    memory_type: (raw.memory_type === "episode" || raw.memory_type === "profile" ? raw.memory_type : "atomic_fact"),
    content: typeof raw.content === "string" ? raw.content : "",
    status,
    revision: typeof raw.revision === "number" ? raw.revision : 1,
    evidence_kind: typeof raw.evidence_kind === "string" ? raw.evidence_kind : null,
    external_use: typeof raw.external_use === "string" ? raw.external_use : "ask",
    origin,
    evidence_status: evidenceStatus,
    validity_days: validityDays,
    valid_until: typeof raw.valid_until === "string" ? raw.valid_until : null,
    created_at: typeof raw.created_at === "string" ? raw.created_at : "",
    evidence,
    metadata: isRecord(raw.metadata) ? raw.metadata : undefined,
  };
  if (candidateId) {
    candidateEvidenceCache.set(candidateId, {
      batchId: candidate.batch_id,
      filename: candidate.filename,
      quotes,
    });
  }
  return candidate;
}

export async function gatewayGetCandidates(filters: {
  status?: string;
  kind?: string;
  origin?: string;
  evidence?: string;
  batch_id?: string;
} = {}): Promise<ReviewCandidate[]> {
  const spaceId = requireSpaceId();
  const collected: ReviewCandidate[] = [];
  let cursor = "";
  for (let page = 0; page < 20; page += 1) {
    const params = new URLSearchParams({ space_id: spaceId, limit: "100" });
    if (filters.status && filters.status !== "all") params.set("status", filters.status);
    if (filters.batch_id) params.set("batch_id", filters.batch_id);
    if (cursor) params.set("cursor", cursor);
    const data = await gatewayData<{ items?: unknown[]; next_cursor?: string | null }>(
      `/v1/vault/candidates?${params.toString()}`,
    );
    for (const raw of data.items ?? []) {
      if (isRecord(raw)) collected.push(mapCandidate(raw));
    }
    cursor = typeof data.next_cursor === "string" ? data.next_cursor : "";
    if (!cursor) break;
  }
  return collected.filter((candidate) => {
    if (filters.kind && candidate.kind !== filters.kind) return false;
    if (filters.origin && candidate.origin !== filters.origin) return false;
    if (filters.evidence) {
      if (filters.evidence === "valid" && candidate.evidence_status !== "valid") return false;
      if (filters.evidence === "invalid" && !["missing", "mismatch"].includes(candidate.evidence_status)) return false;
      if (filters.evidence !== "valid" && filters.evidence !== "invalid" && candidate.evidence_status !== filters.evidence) return false;
    }
    return true;
  });
}

export async function gatewayCreateManualCandidate(_input: ManualCandidateInput): Promise<ReviewCandidate> {
  throw new Error(
    pickLocale(
      "Gateway 模式暂不支持人工新增候选，请在 Gateway 工作台操作或切换到直连 Vault。",
      "Manual candidate creation is not available in Gateway mode. Use the Gateway workspace or switch to direct Vault.",
    ),
  );
}

export async function gatewayGetCandidateSource(
  candidateId: string,
  messageId: string,
  content: string,
): Promise<SourceConversation> {
  const cached = candidateEvidenceCache.get(candidateId);
  const quote = cached?.quotes.get(messageId);
  return {
    batch_id: cached?.batchId ?? "",
    filename: cached?.filename ?? "",
    conversation_id: messageId,
    selected_message_id: messageId,
    source_segment: null,
    messages: [{
      id: messageId,
      ordinal: 0,
      role: "user",
      content: quote || content,
      timestamp_ms: null,
    }],
  };
}

export async function gatewayConfirmCandidate(
  candidate: ReviewCandidate,
  changes: CandidateChanges,
  confirmAsManual = false,
): Promise<void> {
  await gatewayData<JsonRecord>(
    `/v1/vault/candidates/${encodeURIComponent(candidate.id)}/confirm`,
    {
      method: "POST",
      headers: JSON_HEADERS,
      body: JSON.stringify({
        space_id: requireSpaceId(),
        project_id: candidate.project_id || candidate.namespace,
        revision: candidate.revision,
        content: changes.content,
        kind: changes.kind,
        external_use: changes.external_use,
        validity_days: changes.validity_days,
        evidence_kind: candidate.origin === "manual" || confirmAsManual ? "human_authored" : "human_verified",
        confirm_as_manual: confirmAsManual,
      }),
    },
  );
}

export async function gatewayRejectCandidate(candidate: ReviewCandidate): Promise<void> {
  await gatewayData<JsonRecord>(
    `/v1/vault/candidates/${encodeURIComponent(candidate.id)}/reject`,
    {
      method: "POST",
      headers: JSON_HEADERS,
      body: JSON.stringify({
        space_id: requireSpaceId(),
        revision: candidate.revision,
      }),
    },
  );
}

// --- Import Flow ---

interface PendingImport {
  transferId: string;
  filename: string;
  mediaType: string;
  fileSize: number;
  sha256: string;
  sourceType: string;
  projectId: string;
}

interface GatewayJobView {
  job_id?: string;
  batch_id?: string | null;
  project_id?: string;
  status?: string;
  candidate_count?: number;
  error?: { message?: string } | null;
}

const pendingImports = new Map<string, PendingImport>();
const batchImports = new Map<string, PendingImport>();
const batchJobIds = new Map<string, string>();

function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  const chunkSize = 0x8000;
  for (let index = 0; index < bytes.length; index += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(index, index + chunkSize));
  }
  return btoa(binary);
}

async function fileToBase64(file: File): Promise<string> {
  const buffer = await file.arrayBuffer();
  return bytesToBase64(new Uint8Array(buffer));
}

function mapJobStatusToExtraction(status: string | undefined): string {
  switch (status) {
    case "succeeded": return "extracted";
    case "failed": return "failed";
    case "cancelled": return "cancelled";
    case "running": return "running";
    default: return "queued";
  }
}

function mapJobToBatch(job: GatewayJobView, fallbackBatchId: string, fallbackProjectId = ""): ImportBatch {
  const batchId = typeof job.batch_id === "string" && job.batch_id ? job.batch_id : fallbackBatchId;
  const meta = batchImports.get(batchId);
  return {
    batch_id: batchId,
    source_type: meta?.sourceType ?? "generic",
    original_filename: meta?.filename ?? "",
    app_id: "",
    project_id: typeof job.project_id === "string" ? job.project_id : meta?.projectId ?? fallbackProjectId,
    user_id: "",
    agent_id: "",
    raw_file_hash: meta?.sha256 ?? "",
    umif_package_id: "",
    umif_record_count: 0,
    conversation_count: 0,
    message_count: 0,
    duplicate_message_count: 0,
    archived_at: "",
    extraction_status: mapJobStatusToExtraction(job.status),
  };
}

function extractionResultFromJob(job: GatewayJobView): ExtractionResult {
  return {
    status: "extracted",
    method: "local",
    candidate_count: Number(job.candidate_count ?? 0),
    candidate_scope: null,
    deferred_tool_message_count: 0,
    unsupported_role_message_count: 0,
  };
}

async function fetchGatewayJob(batchOrJobId: string): Promise<GatewayJobView> {
  const jobId = batchJobIds.get(batchOrJobId) ?? batchOrJobId;
  const params = new URLSearchParams({ space_id: requireSpaceId() });
  return gatewayData<GatewayJobView>(
    `/v1/vault/jobs/${encodeURIComponent(jobId)}?${params.toString()}`,
  );
}

export async function gatewayPreviewImport(
  file: File,
  sourceType: string,
  projectId: string,
  signal: AbortSignal,
): Promise<ImportPreview> {
  if (file.size > 16 * 1024 * 1024) {
    throw new Error(
      pickLocale(
        "文件超过 Gateway 16 MiB 上传限制，请拆分后重试。",
        "File exceeds the Gateway 16 MiB upload limit. Split it and retry.",
      ),
    );
  }
  const spaceId = requireSpaceId();
  const contentBase64 = await fileToBase64(file);
  const mediaType = file.type || "application/octet-stream";
  const uploadPayload = await gatewayData<JsonRecord>("/v1/vault/uploads", {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({
      filename: file.name,
      media_type: mediaType,
      content_base64: contentBase64,
    }),
    signal,
  });
  const upload = isRecord(uploadPayload.data) ? uploadPayload.data : uploadPayload;
  const transferId = typeof upload.transfer_id === "string" ? upload.transfer_id : "";
  if (!transferId) throw new Error(pickLocale("Gateway 上传暂存失败：未返回 transfer_id。", "Gateway upload failed: missing transfer_id."));
  const preview = await gatewayData<JsonRecord>("/v1/vault/imports/preview", {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({
      space_id: spaceId,
      project_id: projectId,
      transfer_id: transferId,
      source: { kind: "transfer", transfer_id: transferId },
      filename: file.name,
      media_type: mediaType,
    }),
    signal,
  });
  const previewId = typeof preview.preview_id === "string" ? preview.preview_id : "";
  if (!previewId) throw new Error(pickLocale("Gateway 导入预览失败：未返回 preview_id。", "Gateway import preview failed: missing preview_id."));
  const warnings = stringArray(preview.warnings);
  if (preview.importable === false) {
    throw new Error(
      warnings[0] ||
        pickLocale("该文件格式不支持 Gateway 导入。", "This file format is not supported by Gateway import."),
    );
  }
  const sha256 = typeof preview.content_sha256 === "string"
    ? preview.content_sha256
    : typeof upload.sha256 === "string" ? upload.sha256 : "";
  const documentCount = Number(preview.document_count ?? 0);
  pendingImports.set(previewId, {
    transferId,
    filename: file.name,
    mediaType,
    fileSize: file.size,
    sha256,
    sourceType,
    projectId,
  });
  return {
    preview_id: previewId,
    source_type: sourceType,
    filename: file.name,
    file_size: file.size,
    raw_file_hash: sha256,
    umif_package_id: previewId,
    umif_record_count: Number.isFinite(documentCount) ? documentCount : 0,
    umif_warnings: warnings,
    conversation_count: Number.isFinite(documentCount) ? documentCount : 0,
    message_count: 0,
    duplicate_message_count: 0,
    tool_call_count: 0,
    tool_result_count: 0,
    duplicate_tool_event_count: 0,
    source_event_conflict_count: 0,
    skipped_event_counts: {},
    warnings,
    messages: [],
    tool_events: [],
    duplicate_batch_id: null,
    import_report: { counts: { documents: Number.isFinite(documentCount) ? documentCount : 0 }, warnings },
  };
}

export async function gatewayCancelPreview(previewId: string): Promise<void> {
  pendingImports.delete(previewId);
}

export async function gatewayCommitImport(previewId: string, projectId: string): Promise<ImportBatch> {
  const meta = pendingImports.get(previewId);
  if (!meta) {
    throw new Error(
      pickLocale(
        "导入预览上下文已失效，请重新上传文件生成预览。",
        "Import preview context is no longer available. Upload the file again to regenerate the preview.",
      ),
    );
  }
  const data = await gatewayData<GatewayJobView>("/v1/vault/imports", {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({
      space_id: requireSpaceId(),
      project_id: projectId,
      transfer_id: meta.transferId,
      source: { kind: "transfer", transfer_id: meta.transferId },
      preview_id: previewId,
      extract: true,
    }),
  });
  const batchId = typeof data.batch_id === "string" ? data.batch_id : "";
  if (batchId) {
    batchImports.set(batchId, meta);
    if (typeof data.job_id === "string" && data.job_id) batchJobIds.set(batchId, data.job_id);
  }
  if (typeof data.job_id === "string" && data.job_id) {
    batchJobIds.set(data.job_id, data.job_id);
  }
  return mapJobToBatch(data, batchId, projectId);
}

export async function gatewayGetImportStatus(
  batchId: string,
): Promise<ImportBatch & { extraction_result: ExtractionResult | null; error_message: string | null }> {
  const job = await fetchGatewayJob(batchId);
  const batch = mapJobToBatch(job, batchId);
  const jobId = batchJobIds.get(batchId);
  if (jobId) batchJobIds.set(batch.batch_id, jobId);
  const failed = job.status === "failed" || job.status === "cancelled";
  return {
    ...batch,
    extraction_result: job.status === "succeeded" ? extractionResultFromJob(job) : null,
    error_message: failed ? (job.error?.message ?? null) : null,
  };
}

export async function gatewayExtractImport(batchId: string): Promise<ExtractionResult> {
  let job = await fetchGatewayJob(batchId);
  for (let attempt = 0; attempt < 8; attempt += 1) {
    if (job.status === "succeeded") return extractionResultFromJob(job);
    if (job.status === "failed" || job.status === "cancelled") {
      throw new Error(
        job.error?.message ||
          pickLocale("Gateway 后台抽取已停止，原文仍已保存。", "Gateway extraction stopped; the raw archive remains saved."),
      );
    }
    await sleep(1500);
    job = await fetchGatewayJob(batchId);
  }
  throw new Error(
    pickLocale(
      `Gateway 导入任务仍在处理中，请稍后在“候选审核”查看抽取结果。`,
      "Gateway import job is still processing. Check Candidate Review shortly for extracted candidates.",
    ),
  );
}

// --- Memory Pack ---

export async function gatewayPreviewMemoryPack(
  request: PackPreviewRequest,
  signal?: AbortSignal,
): Promise<PackPreview> {
  if (request.evidence_mode === "snippet" || request.evidence_mode === "full") {
    throw new Error(
      pickLocale(
        "Gateway Memory Pack 仅支持“不包含证据”或“仅证据 ID”模式，请切换证据选项或使用直连 Vault。",
        "Gateway Memory Pack supports only 'none' or 'id' evidence modes. Change evidence mode or use direct Vault.",
      ),
    );
  }
  const body: Record<string, unknown> = {
    space_id: requireSpaceId(),
    kinds: request.kinds,
    format: request.format,
    token_budget: request.token_budget,
    evidence_mode: request.evidence_mode,
  };
  if (Array.isArray(request.memory_ids)) body.memory_ids = request.memory_ids;
  return gatewayData<PackPreview>("/v1/vault/packs/preview", {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify(body),
    signal,
  });
}

export async function gatewayExportMemoryPack(_request: PackExportRequest): Promise<PackExport> {
  throw new Error(
    pickLocale(
      "Gateway 模式不提供直接导出接口：请先通过“授权此 Pack”生成草稿与授权，再按授权交付 Memory Pack，或切换到直连 Vault。",
      "Gateway mode does not offer direct export. Authorize the Pack to create a draft and grant, deliver via grant, or switch to direct Vault.",
    ),
  );
}

export async function gatewayDeliverPack(
  packId: string,
  grantId: string,
  extra: Record<string, unknown> = {},
): Promise<PackExport> {
  return gatewayData<PackExport>(`/v1/vault/packs/${encodeURIComponent(packId)}/deliver`, {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({ space_id: requireSpaceId(), grant_id: grantId, ...extra }),
  });
}

export async function gatewayCreatePackDraft(body: PackExportRequest): Promise<FixedDraft> {
  if (body.evidence_mode !== "none" && body.evidence_mode !== "id") {
    throw new Error(
      pickLocale(
        "Gateway Memory Pack 仅支持“不包含证据”或“仅证据 ID”模式，请切换证据选项。",
        "Gateway Memory Pack supports only 'none' or 'id' evidence modes.",
      ),
    );
  }
  const data = await gatewayData<JsonRecord>("/v1/vault/packs/draft", {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({
      space_id: requireSpaceId(),
      kinds: body.kinds,
      format: body.format,
      token_budget: body.token_budget,
      evidence_mode: body.evidence_mode,
      memory_ids: body.memory_ids,
      preview_sha256: body.preview_sha256,
      preview_generated_at: body.preview_generated_at,
      confirmed_ask_ids: body.confirmed_ask_ids,
      confirm_evidence: body.confirm_evidence,
      confirm_unrecoverable_transfer: body.confirm_unrecoverable_transfer,
      delivery_action: body.delivery_action,
    }),
  });
  const draftId = typeof data.draft_id === "string" ? data.draft_id : "";
  if (!draftId) throw new Error(pickLocale("Gateway Pack 草稿创建失败。", "Gateway Pack draft creation failed."));
  return {
    draft_id: draftId,
    project_ids: stringArray(data.project_ids).length ? stringArray(data.project_ids) : body.namespaces,
    kinds: body.kinds,
    token_budget: body.token_budget,
    evidence_mode: body.evidence_mode,
    included_count: Number(data.included_count ?? 0),
    estimated_tokens: Number(data.estimated_tokens ?? 0),
    require_payment: false,
    sandbox_mode: false,
  };
}

// --- Grants & MCP ---

const UI_TO_GATEWAY_OPERATION: Record<GatewayOperation, string> = {
  search_memory: "memory.search",
  get_memory: "memory.get",
  get_evidence: "evidence.get",
  build_context: "context.build",
  get_pack_info: "pack.info",
  read_memory_pack: "pack.deliver",
};

const GATEWAY_TO_UI_OPERATION: Record<string, GatewayOperation> = {
  "search_memory": "search_memory",
  "get_memory": "get_memory",
  "get_evidence": "get_evidence",
  "build_context": "build_context",
  "get_pack_info": "get_pack_info",
  "read_memory_pack": "read_memory_pack",
  "memory.search": "search_memory",
  "memory.get": "get_memory",
  "evidence.get": "get_evidence",
  "context.build": "build_context",
  "pack.info": "get_pack_info",
  "pack.deliver": "read_memory_pack",
};

const grantVersions = new Map<string, number>();

function toGatewayOperation(operation: GatewayOperation): string {
  return UI_TO_GATEWAY_OPERATION[operation] ?? operation;
}

function toUiOperation(raw: string): GatewayOperation | null {
  return GATEWAY_TO_UI_OPERATION[raw] ?? null;
}

function normalizeGrantStatus(raw: unknown): Grant["status"] {
  return raw === "revoked" || raw === "expired" || raw === "consumed" || raw === "stale" ? raw : "active";
}

function mapGrant(raw: JsonRecord): Grant {
  const grantId = String(raw.grant_id ?? raw.id ?? "");
  const rawSubject = raw.subject;
  const subject = typeof raw.subject_label === "string" && raw.subject_label.trim()
    ? raw.subject_label
    : typeof rawSubject === "string"
      ? rawSubject
      : isRecord(rawSubject)
        ? String(rawSubject.subject_did ?? rawSubject.app_id ?? rawSubject.subject_type ?? "")
        : "";
  const operations = stringArray(raw.operations)
    .map(toUiOperation)
    .filter((operation): operation is GatewayOperation => Boolean(operation));
  const kinds = stringArray(raw.kinds)
    .filter((kind): kind is Grant["kinds"][number] => kind === "fact" || kind === "episode" || kind === "profile");
  const evidenceMode = raw.evidence_mode === "id" || raw.evidence_mode === "snippet" ? raw.evidence_mode : "none";
  const version = Number(raw.version ?? raw.grant_revision ?? 1);
  if (grantId) grantVersions.set(grantId, version);
  const createdAt = typeof raw.created_at === "string" ? raw.created_at : new Date().toISOString();
  const expiresAt = typeof raw.expires_at === "string"
    ? raw.expires_at
    : typeof raw.valid_until === "string" && raw.valid_until
      ? raw.valid_until
      : createdAt;
  return {
    id: grantId,
    subject,
    purpose: typeof raw.purpose === "string" ? raw.purpose : "",
    mode: raw.mode === "approved_pack" ? "approved_pack" : "live_scope",
    project_ids: stringArray(raw.project_ids),
    kinds: kinds.length ? kinds : ["episode", "profile"],
    operations: operations.length ? operations : ["search_memory"],
    expires_in_hours: 24,
    token_budget: Number(raw.token_budget ?? 4000),
    evidence_mode: evidenceMode,
    requests_per_minute: Number(raw.requests_per_minute ?? 30),
    confirm_transfer: true,
    confirm_future_allow: true,
    version,
    fingerprint: String(raw.fingerprint ?? grantId),
    created_at: createdAt,
    expires_at: expiresAt,
    status: normalizeGrantStatus(raw.status),
    pack_id: typeof raw.pack_id === "string" ? raw.pack_id : null,
    last_used_at: typeof raw.last_used_at === "string" ? raw.last_used_at : null,
  };
}

export async function gatewayListGrants(
  bucket: "all" | "active" | "history",
  limit: number,
  offset: number,
): Promise<GatewayGrantPage> {
  const params = new URLSearchParams({ space_id: requireSpaceId() });
  const data = await gatewayData<{ items?: unknown[] }>(`/v1/vault/grants?${params.toString()}`);
  const all = (data.items ?? []).filter(isRecord).map(mapGrant);
  const matching = bucket === "all"
    ? all
    : all.filter((grant) => bucket === "active" ? grant.status === "active" : grant.status !== "active");
  return {
    items: matching.slice(offset, offset + limit),
    total: matching.length,
    limit,
    offset,
  };
}

function toGatewaySubject(raw: string): { subject: Record<string, unknown>; subject_label: string } {
  const trimmed = raw.trim();
  if (!trimmed) throw new Error(pickLocale("请输入授权主体。", "Enter a grant subject."));
  if (trimmed.toLowerCase().startsWith("agent:")) {
    const identifier = trimmed.slice(6).trim();
    if (identifier.length < 5) {
      throw new Error(pickLocale("Agent 主体标识至少需要 5 个字符。", "Agent subject identifier must be at least 5 characters."));
    }
    return {
      subject: { subject_type: "agent", subject_did: identifier },
      subject_label: trimmed,
    };
  }
  if (trimmed.length < 5) {
    throw new Error(pickLocale("授权主体标识至少需要 5 个字符。", "Grant subject identifier must be at least 5 characters."));
  }
  return {
    subject: { subject_type: "memo", subject_did: trimmed },
    subject_label: trimmed,
  };
}

export async function gatewayCreateGrant(body: GrantInput, requestKey: string): Promise<Grant> {
  const { subject, subject_label } = toGatewaySubject(body.subject);
  const payload: Record<string, unknown> = {
    space_id: requireSpaceId(),
    project_ids: body.project_ids,
    subject,
    subject_label,
    purpose: body.purpose,
    mode: body.mode,
    kinds: body.kinds,
    operations: body.operations.map(toGatewayOperation),
    expires_in_hours: body.expires_in_hours,
    token_budget: body.token_budget,
    evidence_mode: body.evidence_mode,
    requests_per_minute: body.requests_per_minute,
    confirm_transfer: body.confirm_transfer,
    confirm_future_allow: body.confirm_future_allow,
  };
  if (body.draft_id) payload.draft_id = body.draft_id;
  const data = await gatewayData<JsonRecord>("/v1/vault/grants", {
    method: "POST",
    headers: { ...JSON_HEADERS, "Idempotency-Key": requestKey },
    body: JSON.stringify(payload),
  });
  return mapGrant(data);
}

export async function gatewayRevokeGrant(id: string): Promise<Grant> {
  const payload: Record<string, unknown> = { space_id: requireSpaceId() };
  const revision = grantVersions.get(id);
  if (revision) payload.grant_revision = revision;
  const data = await gatewayData<JsonRecord>(`/v1/vault/grants/${encodeURIComponent(id)}/revoke`, {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify(payload),
  });
  return mapGrant(isRecord(data) ? data : { grant_id: id, status: "revoked" });
}

export async function gatewayGetGrantAudit(id: string): Promise<AuditRow[]> {
  const params = new URLSearchParams({ space_id: requireSpaceId() });
  const data = await gatewayData<{ items?: unknown[] }>(
    `/v1/vault/grants/${encodeURIComponent(id)}/audit?${params.toString()}`,
  );
  return (data.items ?? []).filter(isRecord).map((item, index) => {
    const eventId = String(item.event_id ?? item.id ?? `${id}-${index}`);
    const metadata: Record<string, unknown> = {};
    for (const key of ["grant_id", "grant_revision", "request_id", "actor_memo_did", "agent_did"]) {
      const value = item[key];
      if (value !== undefined && value !== null) metadata[key] = value;
    }
    return {
      id: eventId,
      operation: String(item.operation_id ?? item.operation ?? ""),
      transport: String(item.transport ?? "gateway"),
      created_at: String(item.occurred_at ?? item.created_at ?? ""),
      outcome: String(item.status ?? item.outcome ?? ""),
      reason: typeof item.reason_code === "string"
        ? item.reason_code
        : typeof item.reason === "string" ? item.reason : null,
      metadata_json: Object.keys(metadata).length ? JSON.stringify(metadata) : undefined,
    };
  });
}

export async function gatewayGatewayStatus(): Promise<GatewayStatus> {
  const status = await gatewayData<JsonRecord>("/v1/vault/status");
  const data = isRecord(status.data) ? status.data : status;
  return {
    paused: false,
    gateway_url: gatewayBaseUrl(),
    everos_online: data.healthy === true,
    gateway_online: data.enabled !== false,
  };
}

export async function gatewayPauseGateway(_paused: boolean): Promise<{ paused: boolean }> {
  throw new Error(
    pickLocale(
      "Gateway 模式不支持暂停/恢复旧直连网关，请在 Gateway 工作台管理访问状态。",
      "Pausing or resuming the legacy direct gateway is not available in Gateway mode. Manage access in the Gateway workspace.",
    ),
  );
}

export async function gatewayDeleteGrant(_id: string): Promise<void> {
  throw new Error(
    pickLocale(
      "Gateway 模式不支持永久删除旧授权记录，请使用撤销授权或切换到直连 Vault。",
      "Permanently deleting legacy grants is not available in Gateway mode. Revoke the grant or switch to direct Vault.",
    ),
  );
}

export async function gatewayRotateGrant(_id: string): Promise<Grant> {
  throw new Error(
    pickLocale(
      "Gateway 模式不提供旧直连授权凭证轮换，请在 Gateway 工作台重新创建授权。",
      "Legacy grant credential rotation is not available in Gateway mode. Recreate the grant in the Gateway workspace.",
    ),
  );
}

export async function gatewayGetGrantCredential(_id: string): Promise<{ token: string }> {
  throw new Error(
    pickLocale(
      "Gateway 模式不提供旧直连授权凭证（mv_ token），授权访问通过 Gateway 统一会话完成。",
      "Legacy grant tokens (mv_...) are not available in Gateway mode; access uses the Gateway unified session.",
    ),
  );
}

export async function gatewayVerifyGrantToken(_id: string, token: string): Promise<{ matches: boolean }> {
  // Gateway MCP calls authenticate with the unified session cookie plus grant_id;
  // keep the legacy token input usable without contacting direct Vault.
  return { matches: token.trim().startsWith("mv_") };
}

function gatewayMcpToolFor(operation: GatewayOperation): string | null {
  switch (operation) {
    case "search_memory": return "vault.memory.search";
    case "get_memory": return "vault.memory.get";
    case "build_context": return "vault.context.build";
    case "get_evidence": return "vault.evidence.get";
    case "read_memory_pack": return "vault.pack.deliver";
    default: return null;
  }
}

export async function gatewayCallGateway(
  _token: string,
  operation: GatewayOperation,
  body: Record<string, unknown>,
  signal?: AbortSignal,
  grantId?: string,
): Promise<{ ok: boolean; status: number; receipt: string | null; result: unknown }> {
  const tool = gatewayMcpToolFor(operation);
  if (!tool) {
    throw new Error(
      pickLocale(
        `Gateway MCP 暂不支持“${operation}”操作，请改用候选审核/记忆库页面查看真实数据。`,
        `Gateway MCP does not expose "${operation}" yet. Use Candidate Review or Memory Library instead.`,
      ),
    );
  }
  const resolvedGrantId = grantId || (typeof body.grant_id === "string" ? body.grant_id : "");
  if (!resolvedGrantId) {
    throw new Error(pickLocale("缺少 grant_id，无法发起 Gateway MCP 调用。", "Missing grant_id for the Gateway MCP call."));
  }
  const args: Record<string, unknown> = { ...body, space_id: requireSpaceId(), grant_id: resolvedGrantId };
  const { payload } = await requestGateway("/v1/vault/mcp", {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({
      jsonrpc: "2.0",
      id: (typeof crypto !== "undefined" && "randomUUID" in crypto) ? crypto.randomUUID() : `mcp-${Date.now()}`,
      method: "tools/call",
      params: { name: tool, arguments: args },
    }),
    signal,
  });
  const rpc = isRecord(payload) ? payload : {};
  const result = isRecord(rpc.result) ? rpc.result : {};
  const envelope = isRecord(result.structuredContent)
    ? result.structuredContent
    : isRecord(result.data) ? result : {};
  const ok = typeof envelope.execution_status === "string"
    ? envelope.execution_status === "succeeded"
    : Object.keys(envelope).length > 0;
  return {
    ok,
    status: 200,
    receipt: typeof envelope.receipt_id === "string" ? envelope.receipt_id : null,
    result: envelope.data ?? result,
  };
}

// --- Agent Chat ---

interface MappedChatMessage {
  id: string;
  role: string;
  content: string;
  status: string;
  model_id: string | null;
  agent_id?: string | null;
  request_id?: string | null;
}

interface MappedChatDetail {
  id: string;
  project_id: string;
  title: string;
  updated_at: string;
  messages: MappedChatMessage[];
  revision?: number;
}

const sessionRevisions = new Map<string, number>();

function mapChatMessageStatus(raw: unknown): string {
  const status = String(raw ?? "");
  switch (status) {
    case "succeeded":
    case "completed":
      return "completed";
    case "accepted":
    case "running":
    case "pending":
      return "pending";
    case "failed":
    case "partial":
      return "failed";
    case "cancelled":
    case "stopped":
      return "stopped";
    default:
      return status || "completed";
  }
}

function mapChatMessages(raw: unknown): MappedChatMessage[] {
  const entries = Array.isArray(raw)
    ? raw
    : isRecord(raw) && Array.isArray(raw.items) ? raw.items : [];
  return entries.flatMap((item) => {
    if (!isRecord(item)) return [];
    const id = String(item.message_id ?? item.id ?? "");
    if (!id) return [];
    const role = typeof item.role === "string" ? item.role : "user";
    return [{
      id,
      role,
      content: typeof item.content === "string" ? item.content : "",
      status: role === "user" ? "completed" : mapChatMessageStatus(item.status),
      model_id: typeof item.model_id === "string" ? item.model_id : null,
      agent_id: "default",
      request_id: typeof item.request_id === "string" ? item.request_id : null,
    }];
  });
}

function mapChatDetail(raw: JsonRecord): MappedChatDetail {
  const id = String(raw.session_id ?? raw.id ?? "");
  const revision = typeof raw.revision === "number" ? raw.revision : undefined;
  if (id && revision) sessionRevisions.set(id, revision);
  return {
    id,
    project_id: typeof raw.project_id === "string" ? raw.project_id : "",
    title: typeof raw.title === "string" ? raw.title : "",
    updated_at: typeof raw.updated_at === "string" ? raw.updated_at : "",
    messages: mapChatMessages(raw.messages),
    revision,
  };
}

async function fetchChatSessionDetail(sessionId: string): Promise<MappedChatDetail> {
  const params = new URLSearchParams({ space_id: requireSpaceId(), limit: "100" });
  const data = await gatewayData<JsonRecord>(
    `/v1/vault/agent-chat/sessions/${encodeURIComponent(sessionId)}?${params.toString()}`,
  );
  return mapChatDetail(data);
}

async function currentChatSessionRevision(sessionId: string): Promise<number> {
  const cached = sessionRevisions.get(sessionId);
  if (cached) return cached;
  const detail = await fetchChatSessionDetail(sessionId);
  return detail.revision ?? 1;
}

export async function gatewayChatRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const method = (init?.method ?? "GET").toUpperCase();
  const [pathname, queryString = ""] = path.split("?");
  const search = new URLSearchParams(queryString);
  const spaceId = requireSpaceId();
  const jsonHeaders = (init?.headers as Record<string, string> | undefined)?.["Content-Type"]
    ? { ...(init?.headers as Record<string, string>) }
    : JSON_HEADERS;

  if (pathname === "/models" && method === "GET") {
    const data = await gatewayData<{ models?: unknown[] }>("/v1/vault/agent-chat/models");
    const models = (data.models ?? []).filter(isRecord).map((model) => ({
      id: String(model.id ?? model.model_id ?? ""),
      name: String(model.name ?? model.display_name ?? model.id ?? ""),
      agent_id: typeof model.agent_id === "string" ? model.agent_id : "gateway",
      agent_name: typeof model.agent_name === "string" ? model.agent_name : "MEMO Gateway",
    }));
    return { models } as T;
  }

  if (pathname === "/sessions" && method === "GET") {
    const params = new URLSearchParams({ space_id: spaceId, limit: "100" });
    const projectId = search.get("project_id");
    const query = search.get("q");
    if (projectId) params.set("project_id", projectId);
    if (query) params.set("q", query);
    const data = await gatewayData<{ items?: unknown[] }>(`/v1/vault/agent-chat/sessions?${params.toString()}`);
    const sessions = (data.items ?? []).filter(isRecord).map((session) => {
      const id = String(session.session_id ?? session.id ?? "");
      if (id && typeof session.revision === "number") sessionRevisions.set(id, session.revision);
      return {
        id,
        project_id: typeof session.project_id === "string" ? session.project_id : "",
        title: typeof session.title === "string" ? session.title : "",
        updated_at: typeof session.updated_at === "string" ? session.updated_at : "",
        generating: false,
      };
    }).filter((session) => Boolean(session.id));
    return { sessions } as T;
  }

  if (pathname === "/sessions" && method === "POST") {
    const body = isRecord(init?.body) ? init.body : JSON.parse(String(init?.body ?? "{}")) as JsonRecord;
    const projectId = typeof body.project_id === "string" ? body.project_id : "";
    if (!projectId) throw new Error(pickLocale("缺少项目空间 ID。", "Missing project_id."));
    const data = await gatewayData<JsonRecord>("/v1/vault/agent-chat/sessions", {
      method: "POST",
      headers: jsonHeaders,
      body: JSON.stringify({ space_id: spaceId, project_id: projectId }),
    });
    const detail = mapChatDetail(data);
    return { ...detail, messages: detail.messages ?? [] } as T;
  }

  const sessionMatch = pathname.match(/^\/sessions\/([^/]+)(\/messages(?:\/([^/]+)\/cancel)?)?$/);
  if (!sessionMatch) {
    throw new Error(pickLocale(`不支持的 Gateway 对话接口：${pathname}`, `Unsupported Gateway chat endpoint: ${pathname}`));
  }
  const sessionId = decodeURIComponent(sessionMatch[1]);
  const nested = sessionMatch[2] ?? "";
  const messageId = sessionMatch[3] ? decodeURIComponent(sessionMatch[3]) : "";

  if (!nested && method === "GET") {
    const detail = await fetchChatSessionDetail(sessionId);
    return detail as T;
  }

  if (!nested && method === "PATCH") {
    const body = JSON.parse(String(init?.body ?? "{}")) as JsonRecord;
    const title = typeof body.title === "string" ? body.title : "";
    const revision = await currentChatSessionRevision(sessionId);
    const updated = await gatewayData<JsonRecord>(`/v1/vault/agent-chat/sessions/${encodeURIComponent(sessionId)}`, {
      method: "PATCH",
      headers: jsonHeaders,
      body: JSON.stringify({ space_id: spaceId, revision, title }),
    });
    const mapped = mapChatDetail(updated);
    if (mapped.revision) sessionRevisions.set(sessionId, mapped.revision);
    const detail = await fetchChatSessionDetail(sessionId);
    return detail as T;
  }

  if (!nested && method === "DELETE") {
    const revision = await currentChatSessionRevision(sessionId);
    const data = await gatewayData<JsonRecord>(`/v1/vault/agent-chat/sessions/${encodeURIComponent(sessionId)}`, {
      method: "DELETE",
      headers: jsonHeaders,
      body: JSON.stringify({ space_id: spaceId, revision }),
    });
    sessionRevisions.delete(sessionId);
    return data as T;
  }

  if (nested === "/messages" && method === "POST") {
    const body = JSON.parse(String(init?.body ?? "{}")) as JsonRecord;
    const transfers = stringArray(body.gateway_attachment_transfers);
    const attachmentIds: string[] = [];
    for (const transferId of transfers) {
      const attached = await gatewayData<JsonRecord>(
        `/v1/vault/agent-chat/sessions/${encodeURIComponent(sessionId)}/attachments`,
        {
          method: "POST",
          headers: jsonHeaders,
          body: JSON.stringify({ space_id: spaceId, transfer_id: transferId }),
        },
      );
      if (typeof attached.attachment_id === "string") attachmentIds.push(attached.attachment_id);
    }
    const messagePayload: Record<string, unknown> = {
      space_id: spaceId,
      content: typeof body.content === "string" ? body.content : "",
      model_id: typeof body.model_id === "string" ? body.model_id : "",
      use_project_context: body.use_project_context !== false,
      attachment_ids: attachmentIds,
      stream: false,
    };
    if (typeof body.request_id === "string" && body.request_id.trim()) {
      messagePayload.client_message_id = body.request_id.trim().slice(0, 128);
    }
    await gatewayData<JsonRecord>(`/v1/vault/agent-chat/sessions/${encodeURIComponent(sessionId)}/messages`, {
      method: "POST",
      headers: jsonHeaders,
      body: JSON.stringify(messagePayload),
    });
    const detail = await fetchChatSessionDetail(sessionId);
    return detail as T;
  }

  if (nested.startsWith("/messages/") && messageId && method === "POST") {
    await gatewayData<JsonRecord>(
      `/v1/vault/agent-chat/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/cancel`,
      {
        method: "POST",
        headers: jsonHeaders,
        body: JSON.stringify({ space_id: spaceId }),
      },
    );
    const detail = await fetchChatSessionDetail(sessionId);
    return detail as T;
  }

  throw new Error(pickLocale(`不支持的 Gateway 对话接口：${method} ${pathname}`, `Unsupported Gateway chat endpoint: ${method} ${pathname}`));
}

export interface GatewayUploadedAttachment {
  attachment_id: string;
  transfer_id: string;
  filename: string;
  kind: "document" | "image";
  width: number | null;
  height: number | null;
  image_data_url?: string;
  char_count: number;
  truncated: boolean;
  content: string;
  snippet: string;
}

export async function gatewayUploadChatAttachment(file: File): Promise<GatewayUploadedAttachment> {
  if (file.size > 16 * 1024 * 1024) {
    throw new Error(
      pickLocale(
        "附件超过 Gateway 16 MiB 上传限制。",
        "Attachment exceeds the Gateway 16 MiB upload limit.",
      ),
    );
  }
  const contentBase64 = await fileToBase64(file);
  const mediaType = file.type || "application/octet-stream";
  const payload = await gatewayData<JsonRecord>("/v1/vault/uploads", {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({
      filename: file.name,
      media_type: mediaType,
      content_base64: contentBase64,
    }),
  });
  const upload = isRecord(payload.data) ? payload.data : payload;
  const transferId = typeof upload.transfer_id === "string" ? upload.transfer_id : "";
  if (!transferId) throw new Error(pickLocale("附件上传暂存失败。", "Attachment upload staging failed."));
  const isImage = mediaType.startsWith("image/");
  return {
    attachment_id: transferId,
    transfer_id: transferId,
    filename: file.name,
    kind: isImage ? "image" : "document",
    width: null,
    height: null,
    ...(isImage && file.size <= 2 * 1024 * 1024
      ? { image_data_url: `data:${mediaType};base64,${contentBase64}` }
      : {}),
    char_count: file.size,
    truncated: false,
    content: "",
    snippet: "",
  };
}

// --- Legacy direct-only Claude import endpoints ---

export async function gatewayClaudeRequest<T>(
  path: string,
  _method = "GET",
  _body?: BodyInit,
): Promise<T> {
  if (/^imports\/[^/]+\/content-inventory/.test(path)) {
    const batchId = path.split("/")[1] ?? "";
    return {
      batch_id: batchId,
      package_id: "",
      tracks: {},
      agent_events_stored: 0,
      total: 0,
      page: 1,
      page_size: 30,
      items: [],
      source_files: [],
    } as T;
  }
  throw new Error(
    pickLocale(
      "Gateway 模式不提供 Claude/Knowledge 旧直连专用接口，请使用通用导入或切换到直连 Vault。",
      "Claude/Knowledge legacy direct-only endpoints are not available in Gateway mode. Use generic import or switch to direct Vault.",
    ),
  );
}
