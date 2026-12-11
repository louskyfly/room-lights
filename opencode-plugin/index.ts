// Fait reagir les lampes (LSC/Tuya) a ce qui se passe dans OpenCode.
// Le plugin ne parle pas aux lampes : il poste sur le service local room-lights,
// qui applique l'effet et restaure l'etat d'avant.
//
//   session.execution.succeeded -> success   (vert, respiration courte)
//   session.execution.failed    -> failed    (rouge)
//   permission.asked / form.created -> attention (orange : il attend une reponse)
//
// Env optionnel : ROOM_LIGHTS_URL (defaut http://127.0.0.1:8799/event)

import { appendFile } from "node:fs/promises"

const URL_EVENT = process.env.ROOM_LIGHTS_URL || "http://127.0.0.1:8799/event"
const DEBUG_LOG = "C:/Users/sanch/AppData/Local/Temp/oc-room-lights.log"

function debug(msg) {
  appendFile(DEBUG_LOG, `[${new Date().toISOString()}] ${msg}\n`, "utf8").catch(() => {})
}

async function notify(event, sessionID) {
  try {
    await fetch(URL_EVENT, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ event, sessionID, at: Date.now() }),
      signal: typeof AbortSignal.timeout === "function" ? AbortSignal.timeout(1500) : undefined,
    })
    debug(`sent ${event} sid=${sessionID || "-"}`)
  } catch (e) {
    // service eteint : on ne casse jamais le tour de l'agent
    debug(`send ERR ${e?.message || String(e)}`)
  }
}

export default {
  id: "room-lights",

  // Chargeur v2 (OpenChamber / OpenCode 2)
  async setup(ctx) {
    const controller = new AbortController()
    const failed = new Set()
    const lastSent = new Map()
    const seenTypes = new Set()

    const isSubSession = async (sessionID) => {
      try {
        const got = await ctx.session.get({ sessionID })
        const session = got?.data ?? got
        return Boolean(session?.parentID)
      } catch {
        return false
      }
    }

    const fire = async (sessionID, event) => {
      const key = `${sessionID}:${event}`
      const now = Date.now()
      // plusieurs instances du plugin tournent (une par dossier) : on ne joue qu'une fois
      if (now - (lastSent.get(key) || 0) < 3000) return
      lastSent.set(key, now)
      if (event !== "attention" && (await isSubSession(sessionID))) return
      void notify(event, sessionID)
    }

    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
          const type = event?.type
          if (!seenTypes.has(type)) {
            seenTypes.add(type)
            debug(`event ${type}`)
          }

          const body = event?.data || event?.properties || {}
          const sessionID = body.sessionID || body.form?.sessionID || body.request?.sessionID

          if (type === "permission.asked" || type === "form.created") {
            if (sessionID) void fire(sessionID, "attention")
            continue
          }
          if (!sessionID) continue

          if (type === "session.execution.failed") {
            failed.add(sessionID)
            continue
          }
          if (type === "session.execution.succeeded" || type === "session.idle") {
            void fire(sessionID, failed.delete(sessionID) ? "failed" : "success")
          }
        }
      } catch (e) {
        debug(`subscribe ERR ${e?.message || String(e)}`)
      }
    })()

    debug("room-lights charge")
    return () => controller.abort()
  },

  // Chargeur legacy (OpenCode 1)
  async server(input) {
    const failed = new Set()
    const client = input?.client

    return {
      event: async ({ event }) => {
        const body = event?.properties || event?.data || {}
        const sessionID = body.sessionID || body.form?.sessionID

        if (event?.type === "permission.asked" || event?.type === "form.created") {
          if (sessionID) void notify("attention", sessionID)
          return
        }
        if (!sessionID) return

        if (event?.type === "session.execution.failed") {
          failed.add(sessionID)
          return
        }
        if (event?.type !== "session.execution.succeeded") return

        try {
          const got = await client.session.get({ path: { id: sessionID } })
          if (got?.data?.parentID) return
        } catch {}

        void notify(failed.delete(sessionID) ? "failed" : "success", sessionID)
      },
    }
  },
}
