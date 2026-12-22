const TAB_SESSION_KEY = "docucentral_tab_session";
const TAB_SESSION_CHANNEL = "docucentral_tab_session_channel";

export type TabSessionStatus = "active" | "no_other_tabs" | "uncertain";

type TabChannelMessage =
  | { type: "ping"; requesterId: string }
  | { type: "pong"; targetId: string }
  | { type: "logout" };

function readTabStorage(): { accessible: boolean; marked: boolean } {
  if (typeof window === "undefined") {
    return { accessible: false, marked: false };
  }
  try {
    return {
      accessible: true,
      marked: window.sessionStorage.getItem(TAB_SESSION_KEY) === "1",
    };
  } catch {
    return { accessible: false, marked: false };
  }
}

export function isTabSessionMarked(): boolean {
  return readTabStorage().marked;
}

export function markTabSessionActive(): boolean {
  if (typeof window === "undefined") return false;
  try {
    window.sessionStorage.setItem(TAB_SESSION_KEY, "1");
    return true;
  } catch {
    return false;
  }
}

export function clearTabSession(options: { broadcast?: boolean } = {}): void {
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.removeItem(TAB_SESSION_KEY);
  } catch {
    // ignore storage access restrictions
  }
  if (
    options.broadcast !== false &&
    typeof window.BroadcastChannel === "function"
  ) {
    try {
      const ch = new window.BroadcastChannel(TAB_SESSION_CHANNEL);
      ch.postMessage({ type: "logout" } satisfies TabChannelMessage);
      ch.close();
    } catch {
      // ignore BroadcastChannel failures
    }
  }
}

export function subscribeTabSession(onRemoteLogout?: () => void): () => void {
  if (
    typeof window === "undefined" ||
    typeof window.BroadcastChannel !== "function"
  ) {
    return () => {};
  }
  let ch: BroadcastChannel | null = null;
  try {
    ch = new window.BroadcastChannel(TAB_SESSION_CHANNEL);
  } catch {
    return () => {};
  }
  ch.onmessage = (event: MessageEvent<TabChannelMessage>) => {
    const msg = event.data;
    if (!msg || typeof msg !== "object") return;
    if (msg.type === "ping" && isTabSessionMarked()) {
      try {
        ch?.postMessage({
          type: "pong",
          targetId: msg.requesterId,
        } satisfies TabChannelMessage);
      } catch {
        // ignore channel send errors
      }
    } else if (msg.type === "logout") {
      clearTabSession({ broadcast: false });
      onRemoteLogout?.();
    }
  };
  return () => {
    try {
      ch?.close();
    } catch {
      // ignore close errors
    }
  };
}

export async function ensureTabSessionActive(
  options: { timeoutMs?: number; pingIntervalMs?: number } = {},
): Promise<TabSessionStatus> {
  const storageState = readTabStorage();
  if (storageState.marked) {
    return "active";
  }
  if (!storageState.accessible) {
    return "uncertain";
  }
  if (
    typeof window === "undefined" ||
    typeof window.BroadcastChannel !== "function"
  ) {
    return "uncertain";
  }

  const timeoutMs = options.timeoutMs ?? 450;
  const pingIntervalMs = options.pingIntervalMs ?? 110;

  let ch: BroadcastChannel;
  try {
    ch = new window.BroadcastChannel(TAB_SESSION_CHANNEL);
  } catch {
    return "uncertain";
  }

  return await new Promise<TabSessionStatus>((resolve) => {
    let settled = false;
    let intervalId: number | null = null;
    const requesterId =
      typeof crypto !== "undefined" && "randomUUID" in crypto
        ? crypto.randomUUID()
        : `${Date.now()}-${Math.random()}`;

    const cleanup = () => {
      window.clearTimeout(timer);
      if (intervalId !== null) {
        window.clearInterval(intervalId);
      }
      try {
        ch.close();
      } catch {
        // ignore close errors
      }
    };

    const finish = (status: TabSessionStatus) => {
      if (settled) return;
      settled = true;
      cleanup();
      if (status === "active") {
        markTabSessionActive();
      }
      resolve(status);
    };

    const sendPing = () => {
      try {
        ch.postMessage({
          type: "ping",
          requesterId,
        } satisfies TabChannelMessage);
        return true;
      } catch {
        finish("uncertain");
        return false;
      }
    };

    const timer = window.setTimeout(() => finish("no_other_tabs"), timeoutMs);

    ch.onmessage = (event: MessageEvent<TabChannelMessage>) => {
      const msg = event.data;
      if (msg?.type === "pong" && msg.targetId === requesterId) {
        finish("active");
      }
    };

    if (!sendPing()) return;

    if (pingIntervalMs > 0 && pingIntervalMs < timeoutMs) {
      intervalId = window.setInterval(() => {
        if (!settled) {
          sendPing();
        }
      }, pingIntervalMs);
    }
  });
}
