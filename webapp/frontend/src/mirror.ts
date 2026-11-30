import { ref } from 'vue'

// Is this page served by a mirror of the library? A mirror (the backend's
// MIRROR_OF) shows the main library's books and accounts and changes none of
// them: every change is made on the main site, and arrives here within minutes.
//
// `mirrorOf` is the main site's address, or null on the main site itself. It is
// set from /api/library-stats, which App.vue asks as the page loads, and from a
// refusal, which carries the address too, whichever comes first.
export const mirrorOf = ref<string | null>(null)
// ISO-8601 UTC of the mirror's last refresh from the main site, if it says.
export const mirrorRefreshedAt = ref<string | null>(null)

// What the backend answers a change with on a mirror: 403 and this code.
export const MIRROR_REFUSAL_CODE = 'mirror_read_only'

// Counts the refusals met, so that App.vue shows its one notice at each (and
// shows it again when the same thing is tried twice).
export const mirrorRefusals = ref(0)

export function noteMirrorRefusal(main?: string | null) {
  if (main && !mirrorOf.value) mirrorOf.value = main
  mirrorRefusals.value += 1
}

// The same page of the app on the main site: '/register' -> https://main/#/register
export function onMainSite(hashPath = '/'): string {
  return `${mirrorOf.value ?? ''}/#${hashPath}`
}

// The main site's name as a reader would say it: its host, without the scheme.
export function mainSiteName(): string {
  return (mirrorOf.value ?? '').replace(/^https?:\/\//, '')
}
