import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { applyTheme, getChartThemePalette, readStoredTheme, THEME_STORAGE_KEY } from "./theme";

class MemoryStorage implements Storage {
  private map = new Map<string, string>();
  public throwOnGet = false;
  public throwOnSet = false;

  get length(): number {
    return this.map.size;
  }
  clear(): void {
    this.map.clear();
  }
  getItem(key: string): string | null {
    if (this.throwOnGet) throw new Error("SecurityError");
    return this.map.has(key) ? this.map.get(key)! : null;
  }
  key(index: number): string | null {
    return Array.from(this.map.keys())[index] ?? null;
  }
  removeItem(key: string): void {
    this.map.delete(key);
  }
  setItem(key: string, value: string): void {
    if (this.throwOnSet) throw new Error("QuotaExceededError");
    this.map.set(key, String(value));
  }
}

describe("theme persistence and chart palettes", () => {
  let memStorage: MemoryStorage;
  let attrs: Record<string, string>;
  let styleObj: { colorScheme: string };
  const origWindow = globalThis.window;
  const origDocument = globalThis.document;

  beforeEach(() => {
    memStorage = new MemoryStorage();
    attrs = {};
    styleObj = { colorScheme: "" };
    Object.defineProperty(globalThis, "window", {
      value: { localStorage: memStorage },
      configurable: true,
      writable: true,
    });
    Object.defineProperty(globalThis, "document", {
      value: {
        documentElement: {
          setAttribute: (k: string, v: string) => {
            attrs[k] = v;
          },
          style: styleObj,
        },
      },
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
    if (origDocument === undefined) {
      Reflect.deleteProperty(globalThis, "document");
    } else {
      Object.defineProperty(globalThis, "document", {
        value: origDocument,
        configurable: true,
        writable: true,
      });
    }
  });

  it("defaults to system and persists light/dark theme mode", () => {
    expect(readStoredTheme()).toBe("system");

    applyTheme("light");
    expect(memStorage.getItem(THEME_STORAGE_KEY)).toBe("light");
    expect(attrs["data-theme"]).toBe("light");
    expect(styleObj.colorScheme).toBe("light");
    expect(readStoredTheme()).toBe("light");

    applyTheme("dark");
    expect(memStorage.getItem(THEME_STORAGE_KEY)).toBe("dark");
    expect(attrs["data-theme"]).toBe("dark");
    expect(styleObj.colorScheme).toBe("dark");
    expect(readStoredTheme()).toBe("dark");
  });

  it("系统配色变化时保留自动偏好，手动选择优先", () => {
    let dark = true;
    Object.defineProperty(window, "matchMedia", { value: () => ({ matches: dark }) });
    applyTheme("system");
    expect(attrs["data-theme"]).toBe("dark");
    dark = false;
    applyTheme(readStoredTheme());
    expect(attrs["data-theme"]).toBe("light");
    expect(readStoredTheme()).toBe("system");
    applyTheme("dark");
    expect(attrs["data-theme"]).toBe("dark");
  });

  it("gracefully degrades when localStorage throws", () => {
    memStorage.throwOnGet = true;
    memStorage.throwOnSet = true;
    expect(readStoredTheme()).toBe("system");
    expect(() => applyTheme("light")).not.toThrow();
    expect(attrs["data-theme"]).toBe("light");
  });

  it("returns distinct chart palettes for light and dark themes", () => {
    const light = getChartThemePalette("light");
    const dark = getChartThemePalette("dark");
    expect(light.tooltipBg).not.toBe(dark.tooltipBg);
    expect(light.tooltipText).not.toBe(dark.tooltipText);
    expect(light.compareColors).toHaveLength(4);
    expect(dark.compareColors).toHaveLength(4);
    expect(light.piePalette.length).toBeGreaterThanOrEqual(6);
    expect(dark.piePalette.length).toBeGreaterThanOrEqual(6);
  });
});
