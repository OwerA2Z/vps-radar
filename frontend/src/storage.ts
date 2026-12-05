const WATCH_USERS_KEY = "ns_radar_watch_users_v1";
const WATCH_SKUS_KEY = "ns_radar_watch_skus_v1";
const READ_ALERTS_KEY = "ns_radar_read_alerts_v1";

function readSet(key: string): Set<string> {
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return new Set(parsed.filter((x): x is string => typeof x === "string"));
    }
  } catch {
    // 忽略隐私模式或非法 JSON
  }
  return new Set();
}

function writeSet(key: string, values: Set<string>): void {
  try {
    window.localStorage.setItem(key, JSON.stringify(Array.from(values)));
  } catch {
    // 忽略存储配额限制
  }
}

export const localPrefs = {
  getWatchedUsers(): Set<string> {
    return readSet(WATCH_USERS_KEY);
  },
  toggleWatchedUser(creator: string): boolean {
    const set = readSet(WATCH_USERS_KEY);
    const next = !set.has(creator);
    if (next) set.add(creator);
    else set.delete(creator);
    writeSet(WATCH_USERS_KEY, set);
    return next;
  },

  getWatchedSkus(): Set<string> {
    return readSet(WATCH_SKUS_KEY);
  },
  toggleWatchedSku(skuKey: string): boolean {
    const set = readSet(WATCH_SKUS_KEY);
    const next = !set.has(skuKey);
    if (next) set.add(skuKey);
    else set.delete(skuKey);
    writeSet(WATCH_SKUS_KEY, set);
    return next;
  },

  getReadAlerts(): Set<string> {
    return readSet(READ_ALERTS_KEY);
  },
  setAlertRead(alertKey: string, isRead: boolean): Set<string> {
    const set = readSet(READ_ALERTS_KEY);
    if (isRead) set.add(alertKey);
    else set.delete(alertKey);
    writeSet(READ_ALERTS_KEY, set);
    return set;
  },
  markAlertsRead(alertKeys: string[]): Set<string> {
    const set = readSet(READ_ALERTS_KEY);
    for (const k of alertKeys) set.add(k);
    writeSet(READ_ALERTS_KEY, set);
    return set;
  },
};
