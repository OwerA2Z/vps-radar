const LEGACY_WATCH_USERS_KEY = "ns_radar_watch_users_v1";
const LEGACY_WATCH_SKUS_KEY = "ns_radar_watch_skus_v1";
const LEGACY_READ_ALERTS_KEY = "ns_radar_read_alerts_v1";
const PREFS_KEY_V2 = "ns_radar_prefs_v2";

export const MAX_IMPORT_BYTES = 256 * 1024;
export const MAX_IMPORT_SKUS = 200;
export const MAX_IMPORT_USERS = 200;
export const MAX_IMPORT_READ_ALERTS = 2000;

const FORBIDDEN_PROTO_KEYS = new Set(["__proto__", "constructor", "prototype"]);
const SKU_KEY_SAFE_RE = /^[A-Za-z0-9._:-]+$/;
const FORBIDDEN_HTML_CHARS_RE = /[<>'"]/;

interface StoredPrefsV2 {
  version: 2;
  watched_users: string[];
  watched_skus: string[];
  read_alerts: string[];
}

export interface ValidatedPrefsImport {
  groups?: Record<string, string>;
  version: 1;
  watched_skus?: string[];
  watched_users?: string[];
  read_alerts?: string[];
}

export interface ExportPrefsResult {
  json: string;
  byteLength: number;
  exportedSkus: number;
  exportedUsers: number;
  exportedReadAlerts: number;
  trimmedForBytes: boolean;
  truncated: {
    skus: number;
    users: number;
    read_alerts: number;
  };
}

function readLegacyArray(key: string): string[] {
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return Array.from(new Set(parsed.filter((x): x is string => typeof x === "string")));
    }
  } catch {
    // 忽略损坏数据或隐私模式
  }
  return [];
}

function readPrefsAtom(): StoredPrefsV2 {
  try {
    const raw = window.localStorage.getItem(PREFS_KEY_V2);
    if (raw) {
      const parsed = JSON.parse(raw) as Partial<StoredPrefsV2>;
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return {
          version: 2,
          watched_users: Array.isArray(parsed.watched_users)
            ? Array.from(
                new Set(parsed.watched_users.filter((x): x is string => typeof x === "string"))
              )
            : [],
          watched_skus: Array.isArray(parsed.watched_skus)
            ? Array.from(
                new Set(parsed.watched_skus.filter((x): x is string => typeof x === "string"))
              )
            : [],
          read_alerts: Array.isArray(parsed.read_alerts)
            ? Array.from(
                new Set(parsed.read_alerts.filter((x): x is string => typeof x === "string"))
              )
            : [],
        };
      }
    }
  } catch {
    // 回退迁移
  }

  // 首次读取无 v2 时无缝迁移旧版 3 个 v1 key
  const migrated: StoredPrefsV2 = {
    version: 2,
    watched_users: readLegacyArray(LEGACY_WATCH_USERS_KEY),
    watched_skus: readLegacyArray(LEGACY_WATCH_SKUS_KEY),
    read_alerts: readLegacyArray(LEGACY_READ_ALERTS_KEY),
  };
  if (
    migrated.watched_users.length > 0 ||
    migrated.watched_skus.length > 0 ||
    migrated.read_alerts.length > 0
  ) {
    try {
      window.localStorage.setItem(PREFS_KEY_V2, JSON.stringify(migrated));
    } catch {
      // 迁移写回失败不阻断只读访问
    }
  }
  return migrated;
}

function writePrefsAtom(state: StoredPrefsV2, strict = true): void {
  const serialized = JSON.stringify(state);
  try {
    window.localStorage.setItem(PREFS_KEY_V2, serialized);
  } catch (err) {
    if (strict) {
      const reason = err instanceof Error && err.message ? `（${err.message}）` : "";
      throw new Error(`写入浏览器本地存储失败，可能已超出存储配额或处于受限隐私模式${reason}`);
    }
  }
}

function hasControlOrInvalidChars(val: string): boolean {
  if (val.includes("\0")) return true;
  for (let i = 0; i < val.length; i += 1) {
    const code = val.charCodeAt(i);
    if (code < 32 || code === 127) return true;
  }
  return false;
}

function hasForbiddenKeysDeep(node: unknown, depth = 0): boolean {
  if (depth > 8 || node === null || typeof node !== "object") return false;
  if (Array.isArray(node)) {
    return node.some((item) => hasForbiddenKeysDeep(item, depth + 1));
  }
  const obj = node as Record<string, unknown>;
  for (const key of Object.keys(obj)) {
    if (FORBIDDEN_PROTO_KEYS.has(key)) return true;
    if (hasForbiddenKeysDeep(obj[key], depth + 1)) return true;
  }
  return false;
}

function validateStringList(
  raw: unknown,
  fieldName: string,
  maxItems: number,
  maxLen: number,
  pattern?: RegExp
): string[] {
  if (!Array.isArray(raw)) {
    throw new Error(`${fieldName} 必须是字符串数组`);
  }
  if (raw.length > maxItems) {
    throw new Error(`${fieldName} 数量超出上限（最多 ${maxItems} 条）`);
  }
  const seen = new Set<string>();
  const result: string[] = [];
  for (let i = 0; i < raw.length; i += 1) {
    const item = raw[i];
    if (typeof item !== "string") {
      throw new Error(`${fieldName}[${i}] 必须是字符串`);
    }
    if (hasControlOrInvalidChars(item) || FORBIDDEN_HTML_CHARS_RE.test(item)) {
      throw new Error(`${fieldName}[${i}] 包含非法控制字符或特殊符号`);
    }
    const cleaned = item.trim();
    if (!cleaned || cleaned.length > maxLen) {
      throw new Error(`${fieldName}[${i}] 长度须在 1~${maxLen} 个字符之间`);
    }
    if (pattern && !pattern.test(cleaned)) {
      throw new Error(`${fieldName}[${i}] 格式非法（仅允许字母、数字与 . _ : -）`);
    }
    if (!seen.has(cleaned)) {
      seen.add(cleaned);
      result.push(cleaned);
    }
  }
  return result;
}

function utf8ByteLength(text: string): number {
  return new TextEncoder().encode(text).length;
}

export function exportLocalPrefsWithMeta(overrides?: {
  groups?: Record<string, string>;
  watched_skus?: string[];
  watched_users?: string[];
  read_alerts?: string[];
}): ExportPrefsResult {
  const atom = readPrefsAtom();
  const rawSkus = overrides?.watched_skus ?? atom.watched_skus;
  const rawUsers = overrides?.watched_users ?? atom.watched_users;
  const rawAlerts = overrides?.read_alerts ?? atom.read_alerts;

  let skus = rawSkus.slice(0, MAX_IMPORT_SKUS);
  let users = rawUsers.slice(0, MAX_IMPORT_USERS);
  // 已读预警优先保留较新的尾部记录
  let readAlerts =
    rawAlerts.length > MAX_IMPORT_READ_ALERTS
      ? rawAlerts.slice(rawAlerts.length - MAX_IMPORT_READ_ALERTS)
      : [...rawAlerts];

  const exportedAt = new Date().toISOString();
  const buildJson = () =>
    JSON.stringify(
      {
        version: 1,
        exported_at: exportedAt,
        // 体积裁剪后仅保留随本次关注一起导出的分组。
        groups: overrides?.groups && Object.fromEntries(
          [...skus.map(s => "sku:" + s), ...users.map(u => "user:" + u)]
            .filter(id => overrides.groups?.[id]).map(id => [id, overrides.groups?.[id]])),
        watched_skus: skus,
        watched_users: users,
        read_alerts: readAlerts,
      },
      null,
      2
    );

  let json = buildJson();
  let byteLength = utf8ByteLength(json);
  let trimmedForBytes = false;

  // 若 UTF-8 字节数超过 256KB 上限，优先裁剪较旧的 read_alerts（从头部丢弃），保证导出文件 100% 可导回
  while (byteLength > MAX_IMPORT_BYTES && readAlerts.length > 0) {
    trimmedForBytes = true;
    const dropCount = Math.max(1, Math.ceil(readAlerts.length * 0.2));
    readAlerts = readAlerts.slice(dropCount);
    json = buildJson();
    byteLength = utf8ByteLength(json);
  }
  while (byteLength > MAX_IMPORT_BYTES && users.length > 0) {
    trimmedForBytes = true;
    users = users.slice(0, Math.max(0, users.length - Math.max(1, Math.ceil(users.length * 0.2))));
    json = buildJson();
    byteLength = utf8ByteLength(json);
  }
  while (byteLength > MAX_IMPORT_BYTES && skus.length > 0) {
    trimmedForBytes = true;
    skus = skus.slice(0, Math.max(0, skus.length - Math.max(1, Math.ceil(skus.length * 0.2))));
    json = buildJson();
    byteLength = utf8ByteLength(json);
  }

  return {
    json,
    byteLength,
    exportedSkus: skus.length,
    exportedUsers: users.length,
    exportedReadAlerts: readAlerts.length,
    trimmedForBytes,
    truncated: {
      skus: Math.max(0, rawSkus.length - skus.length),
      users: Math.max(0, rawUsers.length - users.length),
      read_alerts: Math.max(0, rawAlerts.length - readAlerts.length),
    },
  };
}

export function exportLocalPrefsJson(overrides?: {
  watched_skus?: string[];
  watched_users?: string[];
  read_alerts?: string[];
}): string {
  return exportLocalPrefsWithMeta(overrides).json;
}

export function parseAndValidatePrefsImport(
  text: string,
  mode: "merge" | "replace" = "merge"
): ValidatedPrefsImport {
  if (typeof text !== "string" || !text.trim()) {
    throw new Error("导入内容为空，请粘贴或选择有效的 JSON 配置文件");
  }
  const byteSize = utf8ByteLength(text);
  if (byteSize > MAX_IMPORT_BYTES) {
    throw new Error("导入文件体积超过 256KB 上限，已拒绝导入");
  }
  if (/"(?:__proto__|constructor|prototype)"\s*:/.test(text)) {
    throw new Error("导入 JSON 包含不安全的保留属性名，已拒绝导入");
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    throw new Error("JSON 语法无效，请检查文件内容是否完整");
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("导入 JSON 根节点必须是对象");
  }
  if (hasForbiddenKeysDeep(parsed)) {
    throw new Error("导入 JSON 包含不安全的保留属性名，已拒绝导入");
  }

  const obj = parsed as Record<string, unknown>;
  if (obj.version !== 1) {
    throw new Error("不支持的配置版本号（仅支持 version: 1）");
  }

  const hasWatchedSkus = Object.prototype.hasOwnProperty.call(obj, "watched_skus");
  const hasLegacySkus = Object.prototype.hasOwnProperty.call(obj, "skus");
  const hasWatchedUsers = Object.prototype.hasOwnProperty.call(obj, "watched_users");
  const hasLegacyUsers = Object.prototype.hasOwnProperty.call(obj, "users");
  const hasReadAlerts = Object.prototype.hasOwnProperty.call(obj, "read_alerts");

  if (hasWatchedSkus && hasLegacySkus) {
    throw new Error("导入 JSON 同时包含 watched_skus 与旧版 skus 字段存在歧义，请仅保留一个");
  }
  if (hasWatchedUsers && hasLegacyUsers) {
    throw new Error("导入 JSON 同时包含 watched_users 与旧版 users 字段存在歧义，请仅保留一个");
  }

  const hasAnySkus = hasWatchedSkus || hasLegacySkus;
  const hasAnyUsers = hasWatchedUsers || hasLegacyUsers;

  if (mode === "replace") {
    const missing: string[] = [];
    if (!hasAnySkus) missing.push("watched_skus（或 skus）");
    if (!hasAnyUsers) missing.push("watched_users（或 users）");
    if (!hasReadAlerts) missing.push("read_alerts");
    if (missing.length > 0) {
      throw new Error(
        `覆盖导入模式必须显式包含 ${missing.join("、")} 字段（如需清空某类请显式填写 []），防止误清空原数据`
      );
    }
  } else if (!hasAnySkus && !hasAnyUsers && !hasReadAlerts) {
    throw new Error(
      "合并导入至少需包含 watched_skus（或 skus）、watched_users（或 users）或 read_alerts 中的一项"
    );
  }

  const result: ValidatedPrefsImport = { version: 1 };
  if (hasWatchedSkus) {
    result.watched_skus = validateStringList(
      obj.watched_skus,
      "watched_skus",
      MAX_IMPORT_SKUS,
      120,
      SKU_KEY_SAFE_RE
    );
  } else if (hasLegacySkus) {
    result.watched_skus = validateStringList(
      obj.skus,
      "skus",
      MAX_IMPORT_SKUS,
      120,
      SKU_KEY_SAFE_RE
    );
  }

  if (hasWatchedUsers) {
    result.watched_users = validateStringList(
      obj.watched_users,
      "watched_users",
      MAX_IMPORT_USERS,
      120
    );
  } else if (hasLegacyUsers) {
    result.watched_users = validateStringList(obj.users, "users", MAX_IMPORT_USERS, 120);
  }

  if (obj.groups !== undefined) {
    if (!obj.groups || typeof obj.groups !== "object" || Array.isArray(obj.groups)) throw new Error("分组格式无效");
    const ids = new Set([...(result.watched_skus ?? []).map(s => "sku:" + s),
      ...(result.watched_users ?? []).map(u => "user:" + u)]);
    result.groups = {};
    for (const [id, value] of Object.entries(obj.groups)) {
      if (!ids.has(id) || typeof value !== "string" || !value.trim() || [":new:", ":select:"].includes(value.trim()) || value.trim().length > 20)
        throw new Error("分组名称无效或包含未关注的项目");
      result.groups[id] = value.trim();
    }
  }
  if (hasReadAlerts) {
    result.read_alerts = validateStringList(
      obj.read_alerts,
      "read_alerts",
      MAX_IMPORT_READ_ALERTS,
      255
    );
  }

  return result;
}

export function importLocalPrefs(
  parsed: ValidatedPrefsImport,
  mode: "merge" | "replace"
): { skus: Set<string>; users: Set<string>; readAlerts: Set<string> } {
  const current = readPrefsAtom();

  const nextSkus =
    parsed.watched_skus === undefined
      ? new Set(current.watched_skus)
      : mode === "replace"
        ? new Set(parsed.watched_skus)
        : new Set([...current.watched_skus, ...parsed.watched_skus]);

  const nextUsers =
    parsed.watched_users === undefined
      ? new Set(current.watched_users)
      : mode === "replace"
        ? new Set(parsed.watched_users)
        : new Set([...current.watched_users, ...parsed.watched_users]);

  const nextReadAlerts =
    parsed.read_alerts === undefined
      ? new Set(current.read_alerts)
      : mode === "replace"
        ? new Set(parsed.read_alerts)
        : new Set([...current.read_alerts, ...parsed.read_alerts]);

  const nextAtom: StoredPrefsV2 = {
    version: 2,
    watched_skus: Array.from(nextSkus),
    watched_users: Array.from(nextUsers),
    read_alerts: Array.from(nextReadAlerts),
  };

  // 单次原子写入，严格抛出任何存储异常，绝不静默吞错或写坏一半
  writePrefsAtom(nextAtom, true);

  return {
    skus: nextSkus,
    users: nextUsers,
    readAlerts: nextReadAlerts,
  };
}

export const localPrefs = {
  getWatchedUsers(): Set<string> {
    return new Set(readPrefsAtom().watched_users);
  },
  toggleWatchedUser(creator: string): boolean {
    const atom = readPrefsAtom();
    const set = new Set(atom.watched_users);
    const next = !set.has(creator);
    if (next) set.add(creator);
    else set.delete(creator);
    writePrefsAtom({ ...atom, watched_users: Array.from(set) }, true);
    return next;
  },

  getWatchedSkus(): Set<string> {
    return new Set(readPrefsAtom().watched_skus);
  },
  toggleWatchedSku(skuKey: string): boolean {
    const atom = readPrefsAtom();
    const set = new Set(atom.watched_skus);
    const next = !set.has(skuKey);
    if (next) set.add(skuKey);
    else set.delete(skuKey);
    writePrefsAtom({ ...atom, watched_skus: Array.from(set) }, true);
    return next;
  },

  getReadAlerts(): Set<string> {
    return new Set(readPrefsAtom().read_alerts);
  },
  setAlertRead(alertKey: string, isRead: boolean): Set<string> {
    const atom = readPrefsAtom();
    const set = new Set(atom.read_alerts);
    if (isRead) {
      // 保持「最旧在前、最新在后」LRU 顺序，确保 256KB 导出裁剪丢弃头部最旧记录、保留尾部最新记录
      set.delete(alertKey);
      set.add(alertKey);
    } else {
      set.delete(alertKey);
    }
    writePrefsAtom({ ...atom, read_alerts: Array.from(set) }, true);
    return set;
  },
  markAlertsRead(alertKeys: string[]): Set<string> {
    const atom = readPrefsAtom();
    const set = new Set(atom.read_alerts);
    for (const k of alertKeys) {
      set.delete(k);
      set.add(k);
    }
    writePrefsAtom({ ...atom, read_alerts: Array.from(set) }, true);
    return set;
  },

  exportLocalPrefsJson,
  exportLocalPrefsWithMeta,
  parseAndValidatePrefsImport,
  importLocalPrefs,
};
