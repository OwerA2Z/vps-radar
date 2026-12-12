import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  exportLocalPrefsWithMeta,
  importLocalPrefs,
  localPrefs,
  MAX_IMPORT_BYTES,
  parseAndValidatePrefsImport,
} from "./storage";

class MemoryStorage implements Storage {
  private map = new Map<string, string>();
  public throwOnSet = false;

  get length(): number {
    return this.map.size;
  }

  clear(): void {
    this.map.clear();
  }

  getItem(key: string): string | null {
    return this.map.has(key) ? this.map.get(key)! : null;
  }

  key(index: number): string | null {
    return Array.from(this.map.keys())[index] ?? null;
  }

  removeItem(key: string): void {
    this.map.delete(key);
  }

  setItem(key: string, value: string): void {
    if (this.throwOnSet) {
      throw new Error("QuotaExceededError");
    }
    this.map.set(key, String(value));
  }
}

describe("storage localPrefs & backup import/export", () => {
  let memStorage: MemoryStorage;
  const origWindow = globalThis.window;

  beforeEach(() => {
    memStorage = new MemoryStorage();
    Object.defineProperty(globalThis, "window", {
      value: { localStorage: memStorage },
      configurable: true,
      writable: true,
    });
  });

  afterEach(() => {
    if (origWindow === undefined) {
      Reflect.deleteProperty(globalThis, "window");
    } else {
      Object.defineProperty(globalThis, "window", {
        value: origWindow,
        configurable: true,
        writable: true,
      });
    }
  });

  it("分组仅随本次导出的机型和用户往返", () => {
    const backup = exportLocalPrefsWithMeta({watched_skus:["test:sku"], watched_users:["alice"],
      groups: {"sku:test:sku":"准备入手", "user:alice":"老朋友", "user:bob":"其他"}});
    expect(parseAndValidatePrefsImport(backup.json, "replace").groups)
      .toEqual({"sku:test:sku":"准备入手", "user:alice":"老朋友"});
    expect(() => parseAndValidatePrefsImport(JSON.stringify({version:1, watched_users:["alice"],
      groups:{"user:bob":"其他"}}))).toThrow(/未关注/);
  });

  it("seamlessly migrates v1 keys into v2 atomic key", () => {
    memStorage.setItem("ns_radar_watch_skus_v1", JSON.stringify(["dmit:lax-eb-wee", "dmit:lax-eb-wee"]));
    memStorage.setItem("ns_radar_watch_users_v1", JSON.stringify(["alice"]));
    memStorage.setItem("ns_radar_read_alerts_v1", JSON.stringify(["a1", "a2"]));

    expect(Array.from(localPrefs.getWatchedSkus())).toEqual(["dmit:lax-eb-wee"]);
    expect(Array.from(localPrefs.getWatchedUsers())).toEqual(["alice"]);
    expect(Array.from(localPrefs.getReadAlerts())).toEqual(["a1", "a2"]);

    const v2Raw = memStorage.getItem("ns_radar_prefs_v2");
    expect(v2Raw).not.toBeNull();
    const v2 = JSON.parse(v2Raw!);
    expect(v2.version).toBe(2);
    expect(v2.watched_skus).toEqual(["dmit:lax-eb-wee"]);
    expect(v2.watched_users).toEqual(["alice"]);
    expect(v2.read_alerts).toEqual(["a1", "a2"]);
  });

  it("supports legacy skus/users keys and rejects conflicting canonical + legacy keys", () => {
    const legacyJson = JSON.stringify({
      version: 1,
      skus: ["dmit:lax-eb-wee"],
      users: ["bob"],
      read_alerts: ["al:1"],
    });
    const parsed = parseAndValidatePrefsImport(legacyJson, "replace");
    expect(parsed.watched_skus).toEqual(["dmit:lax-eb-wee"]);
    expect(parsed.watched_users).toEqual(["bob"]);
    expect(parsed.read_alerts).toEqual(["al:1"]);

    const conflictSku = JSON.stringify({
      version: 1,
      watched_skus: ["dmit:lax-eb-wee"],
      skus: ["bwh:biggerbox"],
    });
    expect(() => parseAndValidatePrefsImport(conflictSku, "merge")).toThrow(/歧义/);

    const conflictUser = JSON.stringify({
      version: 1,
      watched_users: ["alice"],
      users: ["bob"],
    });
    expect(() => parseAndValidatePrefsImport(conflictUser, "merge")).toThrow(/歧义/);
  });

  it("blocks prototype pollution keys in raw JSON", () => {
    const protoRaw = '{"version":1,"watched_skus":["dmit:lax-eb-wee"],"__proto__":{"polluted":true}}';
    expect(() => parseAndValidatePrefsImport(protoRaw, "merge")).toThrow(/不安全的保留属性名/);

    const ctorRaw = '{"version":1,"constructor":{"prototype":{"x":1}},"watched_skus":[]}';
    expect(() => parseAndValidatePrefsImport(ctorRaw, "merge")).toThrow(/不安全的保留属性名/);
  });

  it("rejects replace mode when any required field is missing", () => {
    const partial = JSON.stringify({
      version: 1,
      watched_skus: ["dmit:lax-eb-wee"],
      watched_users: ["alice"],
    });
    expect(() => parseAndValidatePrefsImport(partial, "replace")).toThrow(/read_alerts/);
  });

  it("throws strictly on storage write failure without swallowing errors", () => {
    memStorage.throwOnSet = true;
    expect(() => localPrefs.toggleWatchedSku("dmit:lax-eb-wee")).toThrow(/写入浏览器本地存储失败/);
    expect(() => localPrefs.setAlertRead("al:1", true)).toThrow(/写入浏览器本地存储失败/);
    const valid = parseAndValidatePrefsImport(
      JSON.stringify({ version: 1, watched_skus: ["dmit:lax-eb-wee"] }),
      "merge"
    );
    expect(() => importLocalPrefs(valid, "merge")).toThrow(/写入浏览器本地存储失败/);
  });

  it("trims oldest read_alerts first under 256KB export limit and preserves newest items", () => {
    // 构造按「最旧在前、最新在后」存储的 1800 条超长预警 key（总 JSON > 256KB）
    const pad = "x".repeat(160);
    const oldestFirst = Array.from({ length: 1800 }, (_, i) => `alert_${String(i).padStart(4, "0")}_${pad}`);
    localPrefs.markAlertsRead(oldestFirst);

    const exported = exportLocalPrefsWithMeta();
    expect(exported.trimmedForBytes).toBe(true);
    expect(exported.byteLength).toBeLessThanOrEqual(MAX_IMPORT_BYTES);
    expect(exported.truncated.read_alerts).toBeGreaterThan(0);

    const parsedBack = parseAndValidatePrefsImport(exported.json, "replace");
    const kept = parsedBack.read_alerts ?? [];
    expect(kept.length).toBeGreaterThan(0);
    // 最旧的已被从头部丢弃，最新的尾部记录完整保留
    expect(kept).not.toContain(oldestFirst[0]);
    expect(kept[kept.length - 1]).toBe(oldestFirst[oldestFirst.length - 1]);
    expect(kept[kept.length - 2]).toBe(oldestFirst[oldestFirst.length - 2]);
  });

  it("moves re-marked read alert to tail so newest stays protected from head trim", () => {
    localPrefs.markAlertsRead(["old_1", "old_2", "old_3"]);
    localPrefs.setAlertRead("old_1", true);
    expect(Array.from(localPrefs.getReadAlerts())).toEqual(["old_2", "old_3", "old_1"]);
  });
});
