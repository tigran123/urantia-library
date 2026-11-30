import axios from 'axios'
import router from './router'
import { MIRROR_REFUSAL_CODE, noteMirrorRefusal } from './mirror'

const api = axios.create({
  baseURL: import.meta.env.VITE_API_URL || '/api',
  withCredentials: true,
})

api.interceptors.response.use(
  (response) => response,
  (error) => {
    // On a mirror of the library every change is refused with this code (the
    // backend's mirror_read_only middleware). One place notes it, so no view
    // needs to know: App.vue shows the notice.
    if (error.response?.status === 403 && error.response.data?.code === MIRROR_REFUSAL_CODE) {
      noteMirrorRefusal(error.response.data.main)
    }
    if (error.response && error.response.status === 401) {
      // Public routes that don't require an active session
      const publicRoutes = ['login', 'register', 'set-password', 'forgot-password', 'reset-password']

      // The guest landing flow probes /me on every page load; a 401 there just
      // means "browsing anonymously" and must NOT bounce the visitor to login.
      const isMeProbe = error.config?.url === '/me'

      // Redirect to login if unauthorized AND not already on a public page.
      // Preserve the original destination as ?next= so LoginView can route
      // back to it after a successful sign-in. fullPath includes the hash
      // route's path + query + hash, which is what hash-history needs.
      if (!isMeProbe && router.currentRoute.value.name && !publicRoutes.includes(router.currentRoute.value.name.toString())) {
        const next = router.currentRoute.value.fullPath
        router.push({ name: 'login', query: next && next !== '/' ? { next } : undefined })
      }
    }
    return Promise.reject(error)
  }
)

export type IntegrityMode = 'quick' | 'full'

export interface IntegrityCheck {
  name: string
  ok: boolean
  detail: any
}

export interface IntegrityCheckResult {
  hash_id: string
  mode: IntegrityMode
  ok: boolean
  error: string | null
  checks: IntegrityCheck[]
  verified_at: string
  title: string | null
  original_filename: string | null
  db_update_failed: boolean
}

export interface IntegrityJobSummary {
  job_id: string
  status: 'running' | 'done' | 'cancelled' | 'error'
  mode: IntegrityMode
  total: number
  processed: number
  ok_count: number
  fail_count: number
  started_at: string
  finished_at: string | null
  error: string | null
}

export interface IntegrityJobDetail extends IntegrityJobSummary {
  failures: IntegrityCheckResult[]
  all_results: IntegrityCheckResult[] | null
  all_results_truncated: boolean
}

export const verifyBook = (hashId: string, mode: IntegrityMode) =>
  api.post<IntegrityCheckResult>(
    `/admin/integrity/verify/${encodeURIComponent(hashId)}`,
    null,
    { params: { mode } },
  )

export const startIntegrityJob = (payload: {
  scope: 'all' | 'hash_ids'
  hash_ids?: string[]
  paths?: string[]
  mode: IntegrityMode
}) => api.post<IntegrityJobSummary>('/admin/integrity/jobs', payload)

export const setBulkBookClearance = (payload: { hash_ids: string[]; clearance: number; paths?: string[] }) =>
  api.post<{ updated: number; clearance: number }>('/admin/books/clearance', payload)

export interface RecommendationResponse {
  hash_id: string
  recommended_by: number | null
  recommended_by_name: string | null
  recommended_at: string
  symlink_path: string | null
}

export const recommendBook = (hashId: string) =>
  api.post<RecommendationResponse>(`/admin/books/${encodeURIComponent(hashId)}/recommend`)

export const unrecommendBook = (hashId: string) =>
  api.delete<{ ok: true; removed: string[] }>(`/admin/books/${encodeURIComponent(hashId)}/recommend`)

export const recommendBooksBulk = (hashIds: string[], paths?: string[]) =>
  api.post<{ recommended: number; unchanged: number; errors: { hash_id: string; reason: string }[] }>(
    '/admin/books/recommend/bulk', { hash_ids: hashIds, paths })

export const unrecommendBooksBulk = (hashIds: string[], paths?: string[]) =>
  api.post<{ unrecommended: number; unchanged: number; errors: { hash_id: string; reason: string }[] }>(
    '/admin/books/unrecommend/bulk', { hash_ids: hashIds, paths })

export const getIntegrityJob = (jobId: string, include: 'failures' | 'all' = 'failures') =>
  api.get<IntegrityJobDetail>(
    `/admin/integrity/jobs/${encodeURIComponent(jobId)}`,
    { params: { include } },
  )

export const listIntegrityJobs = () =>
  api.get<{ jobs: IntegrityJobSummary[] }>('/admin/integrity/jobs')

export const cancelIntegrityJob = (jobId: string) =>
  api.delete<IntegrityJobSummary>(`/admin/integrity/jobs/${encodeURIComponent(jobId)}`)

export const searchHashIds = (q: string) =>
  api.get<{ hash_ids: string[]; total: number }>('/search/hash_ids', { params: { q } })

// ---------- Legal documents ----------

// `current_version` mirrors LEGAL_VERSION in webapp/backend/database.py. The
// SPA compares it against the signed-in user's `legal_version_accepted` (via
// /api/me's derived `legal_acceptance_current`) to decide whether to fire the
// re-acceptance modal — but the comparison itself happens server-side.
export interface LegalMeta {
  contact_email: string
  current_version: string
}

export interface CurrentUser {
  email: string
  avatar_url: string | null
  real_name: string | null
  search_per_page: number | null
  is_admin: boolean
  clearance: number
  legal_version_accepted: string | null
  legal_acceptance_current: boolean
}

export const getLegalMeta = () =>
  api.get<LegalMeta>('/legal/meta')

export const acceptLegal = () =>
  api.post<CurrentUser>('/legal/accept')

// ---------- Library stats (footer) ----------

export interface LibraryStats {
  total_books: number
  total_audio: number
  total_video: number
  total_languages: number
  books_added_7d: number
  // Canonical audio/video format sets, used to build the footer's
  // audio/video search links so they match the counts above.
  audio_exts: string[]
  video_exts: string[]
  // Only present for signed-in viewers.
  total_users?: number
  online_users?: number
  online_sessions?: number
  // The main library's address when this host is a mirror of it, else null;
  // and, on a mirror, when it was last refreshed (ISO-8601 UTC) or null.
  mirror_of?: string | null
  mirror_refreshed_at?: string | null
}

export const getLibraryStats = () =>
  api.get<LibraryStats>('/library-stats')

// ---------- Ratings & comments ----------

export interface CommentNode {
  id: number
  author_name: string
  body: string
  status: 'pending' | 'approved'
  created_at: string
  is_own: boolean
  rating: number | null
  replies: CommentNode[]
}

export interface AdminCommentItem {
  id: number
  hash_id: string
  book_title: string | null
  book_path: string | null
  author_name: string
  body: string
  status: string
  parent_id: number | null
  parent_snippet: string | null
  created_at: string
}

export interface AdminCommentsPage {
  comments: AdminCommentItem[]
  total: number
  page: number
  per_page: number
  total_pages: number
}

export const getMyRating = (hashId: string) =>
  api.get<{ hash_id: string; rating: number | null }>(
    `/books/${encodeURIComponent(hashId)}/rating`)

export const setMyRating = (hashId: string, rating: number) =>
  api.post<{ hash_id: string; rating: number | null }>(
    `/books/${encodeURIComponent(hashId)}/rating`, { rating })

export const deleteMyRating = (hashId: string) =>
  api.delete(`/books/${encodeURIComponent(hashId)}/rating`)

export const getComments = (hashId: string) =>
  api.get<{ comments: CommentNode[] }>(
    `/books/${encodeURIComponent(hashId)}/comments`)

export const postComment = (hashId: string, body: string, parentId?: number) =>
  api.post<{ id: number; status: string }>(
    `/books/${encodeURIComponent(hashId)}/comments`,
    { body, parent_id: parentId ?? null })

export const editComment = (commentId: number, body: string) =>
  api.put<{ id: number; status: string }>(`/comments/${commentId}`, { body })

export const deleteComment = (commentId: number) =>
  api.delete(`/comments/${commentId}`)

export const adminListComments = (status: 'pending' | 'recent' = 'pending', page = 1, perPage = 50) =>
  api.get<AdminCommentsPage>('/admin/comments', { params: { status, page, per_page: perPage } })

export const adminApproveComment = (commentId: number) =>
  api.post(`/admin/comments/${commentId}/approve`)

export const adminDeleteComment = (commentId: number) =>
  api.delete(`/admin/comments/${commentId}`)

// ---------- Librarian audit log ----------

export interface AuditActor {
  id: number
  email: string
  real_name: string | null
  avatar_url: string | null
}

export interface AuditLogEntry {
  id: number
  created_at: string
  actor: AuditActor
  action: string
  target_kind: string | null
  target_id: string | null
  summary: string
  details: Record<string, unknown> | null
}

export interface AuditFeed {
  entries: AuditLogEntry[]
  page: number
  per_page: number
  total: number
  total_pages: number
}

export interface AuditLeaderEntry {
  actor: AuditActor
  totals: Record<string, number>
  total: number
}

export interface AuditStats {
  since: string
  leaders: AuditLeaderEntry[]
}

export interface AuditFeedParams {
  page?: number
  per_page?: number
  actor_user_id?: number | null
  action?: string | null
  since?: string | null
}

export const adminAuditFeed = (params: AuditFeedParams = {}) => {
  // Drop null/undefined so axios doesn't serialise them as "null" strings.
  const clean: Record<string, string | number> = {}
  for (const [k, v] of Object.entries(params)) {
    if (v !== null && v !== undefined) clean[k] = v as string | number
  }
  return api.get<AuditFeed>('/admin/audit', { params: clean })
}

export const adminAuditStats = (since?: string | null) =>
  api.get<AuditStats>('/admin/audit/stats', { params: since ? { since } : {} })

// ---------- Feedback / contact-admin ----------

export type FeedbackStatus =
  | 'new' | 'open' | 'triage' | 'progress'
  | 'waiting' | 'resolved' | 'closed' | 'archived'

export type FeedbackInboxFilter = FeedbackStatus | 'all' | 'mine'

export type FeedbackCategory =
  | 'general' | 'bug' | 'feature' | 'book' | 'acquire' | 'other'

export type FeedbackBookSubcategory =
  | 'metadata' | 'corrupt' | 'copyright' | 'inappropriate' | 'duplicate'

export interface AdminBrief {
  id: number
  name: string
  email: string
}

export interface FeedbackRecipientBrief {
  id: number
  name: string
  is_you: boolean
}

export interface FeedbackThreadSummary {
  id: number
  public_id: string
  user_name: string
  user_email: string
  category: FeedbackCategory
  book_subcategory: FeedbackBookSubcategory | null
  subject: string
  status: FeedbackStatus
  book_hash_id: string | null
  book_title: string | null
  book_path: string | null
  recipients: FeedbackRecipientBrief[]
  is_broadcast: boolean
  reply_count: number
  has_unread: boolean
  archived: boolean
  created_at: string
  updated_at: string
}

export interface FeedbackMessageNode {
  id: number
  kind: 'message' | 'admin' | 'internal' | 'status'
  author_name: string
  is_admin: boolean
  is_own: boolean
  body: string
  created_at: string
}

export interface FeedbackAttachmentBrief {
  filename: string
  url: string
  bytes: number
  content_type: string
}

export interface FeedbackThreadDetail extends FeedbackThreadSummary {
  body: string
  book_page: number | null
  diag: Record<string, string> | null
  attachment: FeedbackAttachmentBrief | null
  messages: FeedbackMessageNode[]
  assigned_admin_name: string | null
}

export interface FeedbackCreatePayload {
  category: FeedbackCategory
  book_subcategory?: FeedbackBookSubcategory | null
  subject: string
  body: string
  book_hash_id?: string | null
  book_page?: number | null
  diag?: Record<string, string>
  recipient_admin_ids?: number[]
}

export const createFeedback = (p: FeedbackCreatePayload) =>
  api.post<{ id: number; public_id: string }>('/feedback', p)

export const uploadFeedbackAttachment = (threadId: number, file: File) => {
  const fd = new FormData()
  fd.append('file', file)
  return api.post(`/feedback/${threadId}/attachment`, fd, {
    headers: { 'Content-Type': 'multipart/form-data' },
  })
}

export const listMyFeedback = (status: FeedbackStatus | 'all' = 'all', page = 1, per_page = 50) =>
  api.get<{ total: number; items: FeedbackThreadSummary[] }>(
    '/feedback', { params: { status, page, per_page } })

export const getFeedbackThread = (publicId: string) =>
  api.get<FeedbackThreadDetail>(`/feedback/${encodeURIComponent(publicId)}`)

export const replyToFeedback = (
  threadId: number,
  body: string,
  opts: { internal?: boolean; new_status?: FeedbackStatus } = {},
) => api.post(`/feedback/${threadId}/reply`, { body, ...opts })

export const resolveMyFeedback = (threadId: number) =>
  api.post(`/feedback/${threadId}/resolve`)

export interface AdminFeedbackListResponse {
  total: number
  counts: Record<string, number>
  items: FeedbackThreadSummary[]
}

export const adminListFeedback = (
  status: FeedbackInboxFilter = 'new',
  page = 1, per_page = 50, q = '',
) => api.get<AdminFeedbackListResponse>('/admin/feedback', {
  params: { status, page, per_page, q },
})

export const listAdmins = () =>
  api.get<{ items: AdminBrief[] }>('/admins')

export const adminSetFeedbackStatus = (threadId: number, status: FeedbackStatus, archive = false) =>
  api.patch(`/admin/feedback/${threadId}/status`, { status, archive })

export const adminAssignFeedback = (threadId: number, assignee_id: number | null) =>
  api.post(`/admin/feedback/${threadId}/assign`, { assignee_id })

export const adminDeleteFeedback = (threadId: number) =>
  api.delete(`/admin/feedback/${threadId}`)

export interface AdminFeedbackSettings {
  digest_interval_hours: number
  min_batch_size: number
  urgent_bypass: boolean
  extra_recipients: string[]
  last_digest_at: string | null
  next_eligible_at: string | null
  pending_count: number
}

export const getAdminFeedbackSettings = () =>
  api.get<AdminFeedbackSettings>('/admin/feedback/settings')

export const setAdminFeedbackSettings = (p: Omit<AdminFeedbackSettings,
  'last_digest_at' | 'next_eligible_at' | 'pending_count'>) =>
  api.put('/admin/feedback/settings', p)

export const forceFeedbackDigest = () =>
  api.post<{ ok: true; sent: number }>('/admin/feedback/digest/force')

// ---------- Annotations (highlights + notes) ----------

export type AnnotationAnchor =
  | { type: 'pdf';  page: number; start: { spanIndex: number; offset: number }; end: { spanIndex: number; offset: number } }
  | { type: 'epub'; cfiRange: string }
  | { type: 'html'; containerAnchor: number; startOffset: number; endOffset: number; endContainerAnchor?: number }

export interface Annotation {
  id: number
  hash_id: string
  author_id: number
  author_name: string
  anchor: AnnotationAnchor
  selected_text: string
  text_prefix: string | null
  text_suffix: string | null
  body: string | null
  is_public: boolean
  status: 'pending' | 'approved'
  is_own: boolean
  created_at: string
  updated_at: string
}

export interface AnnotationCreatePayload {
  hash_id: string
  anchor: AnnotationAnchor
  selected_text: string
  text_prefix?: string | null
  text_suffix?: string | null
  body?: string | null
  is_public?: boolean
}

export interface AnnotationUpdatePayload {
  anchor?: AnnotationAnchor
  selected_text?: string
  text_prefix?: string | null
  text_suffix?: string | null
  body?: string | null
  is_public?: boolean
}

export interface AdminAnnotationItem {
  id: number
  hash_id: string
  book_title: string | null
  book_path: string | null
  author_name: string
  selected_text: string
  body: string | null
  created_at: string
}

export interface AdminAnnotationsPage {
  annotations: AdminAnnotationItem[]
  total: number
  page: number
  per_page: number
  total_pages: number
}

export const getAnnotations = (hashId: string) =>
  api.get<{ annotations: Annotation[] }>(
    `/books/${encodeURIComponent(hashId)}/annotations`)

export const createAnnotation = (payload: AnnotationCreatePayload) =>
  api.post<Annotation>('/annotations', payload)

export const updateAnnotation = (id: number, payload: AnnotationUpdatePayload) =>
  api.put<Annotation>(`/annotations/${id}`, payload)

export const deleteAnnotation = (id: number) =>
  api.delete(`/annotations/${id}`)

export const adminListAnnotations = (status: 'pending' | 'approved' = 'pending', page = 1, perPage = 50) =>
  api.get<AdminAnnotationsPage>('/admin/annotations', { params: { status, page, per_page: perPage } })

export const adminApproveAnnotation = (id: number) =>
  api.post(`/admin/annotations/${id}/approve`)

export const adminDeleteAnnotation = (id: number) =>
  api.delete(`/admin/annotations/${id}`)

// ---------- Notification prefs ----------

export interface NotificationPrefs {
  email_on_reply: boolean
  email_on_status: boolean
  email_weekly_summary: boolean
}

export const getMyNotificationPrefs = () =>
  api.get<NotificationPrefs>('/users/me/notification-prefs')

export const setMyNotificationPrefs = (p: NotificationPrefs) =>
  api.put('/users/me/notification-prefs', p)

// ---------- Playlists ----------

export type PlaylistVisibility = 'private' | 'public'

// A playlist member, in the same shape Browse/Search emit so the card and row
// components are shared. Books carry `hash_id` + book fields; directories carry
// `dir_path` + `exists`. `path` is the navigation target (/item/:path for a
// book, /browse/:path for a directory).
export interface PlaylistItem {
  id: number
  item_type: 'book' | 'directory'
  is_dir?: boolean
  position: number
  // book
  hash_id?: string
  title?: string | null
  author?: string | null
  description?: string | null
  cover_url?: string | null
  clearance?: number
  avg_rating?: number | null
  rating_count?: number
  is_recommended?: boolean
  recommended_at?: string | null
  recommended_by_name?: string | null
  name?: string | null
  path?: string | null
  percent?: number | null
  missing?: boolean
  // directory
  dir_path?: string
  exists?: boolean
}

export interface CollageItem {
  item_type: 'book' | 'directory'
  cover_url: string | null
}

export interface PlaylistSummary {
  id: number
  name: string
  description: string | null
  visibility: PlaylistVisibility
  kind: 'normal' | 'bookshelf'
  is_bookshelf: boolean
  share_token: string | null
  item_count: number
  created_at: string
  updated_at: string
  collage: CollageItem[]
}

export interface PlaylistDetail {
  playlist: PlaylistSummary
  items: PlaylistItem[]
}

export interface SharedPlaylist {
  playlist: {
    id: number
    name: string
    description: string | null
    visibility: PlaylistVisibility
    kind: string
    updated_at: string
    created_at: string
    item_count: number
    owner_name: string | null
    is_owner: boolean
    collage: CollageItem[]
  }
  items: PlaylistItem[]
}

export const listPlaylists = () =>
  api.get<{ items: PlaylistSummary[] }>('/playlists')

export const createPlaylist = (p: { name: string; description?: string | null; visibility?: PlaylistVisibility }) =>
  api.post<PlaylistSummary>('/playlists', p)

export const getPlaylist = (id: number) =>
  api.get<PlaylistDetail>(`/playlists/${id}`)

export const updatePlaylist = (id: number, p: { name?: string; description?: string | null; visibility?: PlaylistVisibility }) =>
  api.patch<PlaylistSummary>(`/playlists/${id}`, p)

export const deletePlaylist = (id: number) =>
  api.delete(`/playlists/${id}`)

export const addPlaylistItem = (id: number, body: { book_hash_id?: string; dir_path?: string }) =>
  api.post<{ id: number; item_type: string; book_hash_id: string | null; dir_path: string | null }>(`/playlists/${id}/items`, body)

export const removePlaylistItem = (id: number, itemId: number) =>
  api.delete(`/playlists/${id}/items/${itemId}`)

export const removePlaylistItemByTarget = (id: number, params: { book_hash_id?: string; dir_path?: string }) =>
  api.delete(`/playlists/${id}/items`, { params })

export const reorderPlaylist = (id: number, itemIds: number[]) =>
  api.put(`/playlists/${id}/order`, { item_ids: itemIds })

export const sharePlaylist = (id: number) =>
  api.post<{ token: string; visibility: PlaylistVisibility }>(`/playlists/${id}/share`)

export const unsharePlaylist = (id: number) =>
  api.delete<{ visibility: PlaylistVisibility }>(`/playlists/${id}/share`)

// Telemetry-only: the owner clicked "Copy link" in the Share dialog. Records a
// playlist_link_copy usage event; call fire-and-forget (no state change).
export const notePlaylistLinkCopied = (id: number) =>
  api.post<{ ok: boolean }>(`/playlists/${id}/share-link-copied`)

export const getSharedPlaylist = (token: string) =>
  api.get<SharedPlaylist>(`/shared/${encodeURIComponent(token)}`)

export const copySharedPlaylist = (token: string) =>
  api.post<{ id: number; item_count: number }>(`/shared/${encodeURIComponent(token)}/copy`)

export const getPlaylistMembership = (params: { book_hash_id?: string; dir_path?: string }) =>
  api.get<{ playlist_ids: number[] }>('/playlists/membership', { params })

export const getContainedKeys = () =>
  api.get<{ book_hash_ids: string[]; dir_paths: string[] }>('/playlists/contained-keys')

export default api
