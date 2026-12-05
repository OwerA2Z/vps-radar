export interface AIProviderPreset {
  id: string;
  name: string;
  badge?: string;
  baseUrl: string;
  defaultModel: string;
  models: string[];
  hint: string;
  isCustom?: boolean;
}

export const AI_PROVIDER_PRESETS: AIProviderPreset[] = [
  {
    id: "deepseek",
    name: "DeepSeek",
    badge: "推荐",
    baseUrl: "https://api.deepseek.com",
    defaultModel: "deepseek-flash",
    models: ["deepseek-flash", "deepseek-v4-pro"],
    hint: "国内直连稳定、高性价比，推荐 deepseek-flash（自动关闭思考模式提速）",
  },
  {
    id: "zhipu",
    name: "智谱 BigModel",
    badge: "低成本",
    baseUrl: "https://open.bigmodel.cn/api/paas/v4",
    defaultModel: "glm-4-flash",
    models: ["glm-4-flash", "glm-4-air", "glm-4-plus"],
    hint: "glm-4-flash 极低成本，适合高频 RSS 解析",
  },
  {
    id: "dashscope",
    name: "通义千问（百炼）",
    baseUrl: "https://dashscope.aliyuncs.com/compatible-mode/v1",
    defaultModel: "qwen-turbo",
    models: ["qwen-turbo", "qwen-plus", "qwen-max"],
    hint: "阿里云百炼 OpenAI 兼容接口",
  },
  {
    id: "siliconflow",
    name: "硅基流动 SiliconFlow",
    baseUrl: "https://api.siliconflow.cn/v1",
    defaultModel: "Qwen/Qwen2.5-7B-Instruct",
    models: [
      "Qwen/Qwen2.5-7B-Instruct",
      "deepseek-ai/DeepSeek-V3",
      "Qwen/Qwen2.5-72B-Instruct",
    ],
    hint: "聚合开源模型，支持 DeepSeek 与 Qwen",
  },
  {
    id: "openai",
    name: "OpenAI",
    baseUrl: "https://api.openai.com/v1",
    defaultModel: "gpt-6-luna",
    models: ["gpt-6-luna", "gpt-4.1-mini", "gpt-4o-mini"],
    hint: "OpenAI 官方接口，推荐 gpt-6-luna",
  },
  {
    id: "gemini",
    name: "Gemini",
    baseUrl: "https://generativelanguage.googleapis.com/v1beta/openai",
    defaultModel: "gemini-3.5-flash-lite",
    models: ["gemini-3.5-flash-lite", "gemini-3.8-flash"],
    hint: "Google Gemini OpenAI 兼容端点，推荐 gemini-3.5-flash-lite",
  },
  {
    id: "openrouter",
    name: "OpenRouter",
    baseUrl: "https://openrouter.ai/api/v1",
    defaultModel: "google/gemini-3.5-flash-lite",
    models: [
      "google/gemini-3.5-flash-lite",
      "deepseek/deepseek-flash",
      "openai/gpt-6-luna",
    ],
    hint: "一站式聚合全球主流模型",
  },
  {
    id: "custom",
    name: "自定义 / 中转站",
    baseUrl: "",
    defaultModel: "",
    models: [],
    hint: "支持 One-API / New-API 等任意 OpenAI 兼容地址；粘贴完整 /chat/completions 地址也会自动修正",
    isCustom: true,
  },
];

const CHAT_COMPLETIONS_SUFFIX_RE = /(?:\/chat\/completions)+$/i;
const DOT_SEGMENT_PATH_RE = /(?:^|\/)(?:\.|%2e){1,2}(?:\/|$)/i;
const REASONING_MODEL_RE =
  /(?:^|\/)(?:deepseek-reasoner(?:[-:@].*)?|o1(?:[-_.:@].*)?|o3(?:[-_.:@].*)?|o4(?:[-_.:@].*)?|deepseek-r1(?:[-:@].*)?)$/i;

export interface AiBaseUrlInspection {
  normalized: string;
  error: string | null;
}

/**
 * 校验并归一化 AI Base URL：
 * - 拦截空白、userinfo（@）、query（?）、fragment（#）及非 http/https 协议；
 * - 合法地址自动剥离末尾斜杠与 /chat/completions（忽略大小写），统一协议与主机小写。
 */
export function inspectAiBaseUrl(raw: string): AiBaseUrlInspection {
  const trimmed = (raw || "").trim();
  if (!trimmed) {
    return { normalized: "", error: null };
  }
  if (/\s/.test(trimmed)) {
    return { normalized: "", error: "Base URL 不能包含空白字符" };
  }
  if (trimmed.includes("?") || trimmed.includes("#")) {
    return { normalized: "", error: "Base URL 不能包含查询参数（?）或片段（#）" };
  }
  if (trimmed.includes("@")) {
    return { normalized: "", error: "Base URL 不允许包含用户信息或凭据（@）" };
  }

  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return { normalized: "", error: "Base URL 格式无效，请填写以 https:// 开头的有效地址" };
  }

  const scheme = parsed.protocol.toLowerCase();
  if (scheme !== "http:" && scheme !== "https:") {
    return { normalized: "", error: "Base URL 仅支持 http:// 或 https:// 协议" };
  }
  if (parsed.username || parsed.password) {
    return { normalized: "", error: "Base URL 不允许包含用户信息或凭据（@）" };
  }
  if (parsed.search || parsed.hash) {
    return { normalized: "", error: "Base URL 不能包含查询参数（?）或片段（#）" };
  }
  if (!parsed.hostname) {
    return { normalized: "", error: "Base URL 缺少有效主机名" };
  }

  // 检查原始路径（解析前）是否包含 . / .. 或百分号编码点段（如 /%2e、/%2e%2e），避免与后端路径规范化产生歧义
  const afterScheme = trimmed.slice(scheme.length + 2);
  const slashIdx = afterScheme.indexOf("/");
  const rawPath = slashIdx >= 0 ? afterScheme.slice(slashIdx) : "";
  if (rawPath && DOT_SEGMENT_PATH_RE.test(rawPath)) {
    return {
      normalized: "",
      error: "Base URL 路径不能包含 . / .. 或百分号编码点路径段",
    };
  }

  const host = parsed.host.toLowerCase();
  const path = parsed.pathname
    .replace(/\/+$/, "")
    .replace(CHAT_COMPLETIONS_SUFFIX_RE, "")
    .replace(/\/+$/, "");
  return {
    normalized: `${scheme}//${host}${path}`,
    error: null,
  };
}

export function normalizeAiBaseUrlForMatch(raw: string): string {
  return inspectAiBaseUrl(raw).normalized;
}

/**
 * 匹配当前 Base URL 对应的服务商预设：
 * - 地址含非法协议/userinfo/query/fragment 或格式无效时返回 null（不高亮任何官方预设）；
 * - 未匹配具体预设时返回「自定义 / 中转站」。
 */
export function matchProviderPreset(baseUrl: string): AIProviderPreset | null {
  const inspection = inspectAiBaseUrl(baseUrl);
  if (inspection.error) {
    return null;
  }
  const customPreset =
    AI_PROVIDER_PRESETS.find((p) => p.isCustom) ||
    AI_PROVIDER_PRESETS[AI_PROVIDER_PRESETS.length - 1];
  if (!inspection.normalized) {
    return customPreset;
  }
  const matched = AI_PROVIDER_PRESETS.find(
    (p) => !p.isCustom && normalizeAiBaseUrlForMatch(p.baseUrl) === inspection.normalized
  );
  return matched || customPreset;
}

export function isLikelyReasoningModel(modelName: string): boolean {
  const cleaned = (modelName || "").trim().toLowerCase();
  if (!cleaned) return false;
  if (REASONING_MODEL_RE.test(cleaned)) return true;
  const leaf = cleaned.split("/").pop() || "";
  return leaf.endsWith("-reasoner") || leaf === "r1" || leaf.endsWith("-r1");
}
