import { z } from "zod";

// Ambient prompts are often long task specs (annotation guidelines, report
// formats), so the template's 2,000-char cap was far too low. The engine has no
// limit of its own; this only guards against runaway pastes.
export const MAX_MESSAGE_CHARS = 100_000;

const textPartSchema = z.object({
  text: z
    .string()
    .min(1)
    .max(MAX_MESSAGE_CHARS, {
      error: `Message is too long (max ${MAX_MESSAGE_CHARS.toLocaleString("en-US")} characters).`,
    }),
  type: z.enum(["text"]),
});

const filePartSchema = z.object({
  mediaType: z.enum(["image/jpeg", "image/png"]),
  name: z.string().min(1).max(100),
  type: z.enum(["file"]),
  url: z.url(),
});

const partSchema = z.union([textPartSchema, filePartSchema]);

const userMessageSchema = z.object({
  id: z.uuid(),
  parts: z.array(partSchema),
  role: z.enum(["user"]),
});

const toolApprovalMessageSchema = z.object({
  id: z.string(),
  parts: z.array(z.record(z.string(), z.unknown())),
  role: z.enum(["user", "assistant"]),
});

export const postRequestBodySchema = z.object({
  id: z.uuid(),
  message: userMessageSchema.optional(),
  messages: z.array(toolApprovalMessageSchema).optional(),
  selectedChatModel: z.string(),
  selectedVisibilityType: z.enum(["public", "private"]),
  // Ambient: the engine video this chat is about, and the global run mode/track.
  videoId: z.string().optional(),
  // Ambient: a chat about many videos — a collection, or chosen videos.
  collectionId: z.string().max(64).optional(),
  videoIds: z.array(z.string().max(64)).max(500).optional(),
  ambientMode: z.enum(["agent", "fast"]).optional(),
  // Ambient: the active Studio agent definition (LLM setup). When it overrides
  // anything, the route creates/reuses an engine agent with that model + system
  // + endpoint; otherwise (Vanilla) it uses the engine's default agent.
  agentDef: z
    .object({
      id: z.string().optional(),
      model: z.string().optional(),
      system: z.string().optional(),
      baseUrl: z.string().optional(),
      apiKey: z.string().optional(),
    })
    .optional(),
});

export type PostRequestBody = z.infer<typeof postRequestBodySchema>;
