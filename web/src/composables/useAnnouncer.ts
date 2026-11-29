import { ref } from 'vue'

const RATE_LIMIT_MS = 1500

// Module-scoped: a single shared live region for the whole app shell.
const message = ref('')
let lastAnnounced = ''
let lastAnnouncedAt = 0

export function useAnnouncer() {
  // Drops consecutive duplicates and flood bursts; a dropped message is
  // intentional silence, never a queue replay.
  function announce(msg: string) {
    if (!msg || msg === lastAnnounced) return
    const now = Date.now()
    if (now - lastAnnouncedAt < RATE_LIMIT_MS) return
    lastAnnounced = msg
    lastAnnouncedAt = now
    message.value = msg
  }

  return { message, announce }
}
