import type { InferSelectModel } from "drizzle-orm";
import {
  boolean,
  foreignKey,
  integer,
  json,
  pgTable,
  primaryKey,
  text,
  timestamp,
  uniqueIndex,
  uuid,
  varchar,
} from "drizzle-orm/pg-core";
import type { ResultContent } from "../mcp/results";

export const user = pgTable("User", {
  createdAt: timestamp("createdAt").notNull().defaultNow(),
  email: varchar("email", { length: 64 }).notNull(),
  emailVerified: boolean("emailVerified").notNull().default(false),
  // Set for accounts that sign in with GitHub. The id is GitHub's numeric user
  // id (stable across renames); the login is refreshed at each sign-in.
  githubId: varchar("githubId", { length: 32 }).unique(),
  githubLogin: varchar("githubLogin", { length: 64 }),
  id: uuid("id").primaryKey().notNull().defaultRandom(),
  image: text("image"),
  isAnonymous: boolean("isAnonymous").notNull().default(false),
  name: text("name"),
  password: varchar("password", { length: 64 }),
  updatedAt: timestamp("updatedAt").notNull().defaultNow(),
});

export type User = InferSelectModel<typeof user>;

export const chat = pgTable("Chat", {
  createdAt: timestamp("createdAt").notNull(),
  id: uuid("id").primaryKey().notNull().defaultRandom(),
  title: text("title").notNull(),
  userId: uuid("userId")
    .notNull()
    .references(() => user.id),
  visibility: varchar("visibility", { enum: ["public", "private"] })
    .notNull()
    .default("private"),
  // The engine video this chat is about. A chat maps to one engine session, and
  // a session is bound to one video, so opening the chat must show this video —
  // not whichever one was selected last. Null for chats created before this
  // was recorded (resolved from the engine session on load, then backfilled).
  videoId: varchar("videoId", { length: 64 }),
  // A chat about many videos instead of one: a whole collection, or chosen
  // videos (e.g. moments picked in Search). Fixed for the chat's lifetime, like
  // videoId; at most one of the three is set.
  collectionId: varchar("collectionId", { length: 64 }),
  scopeVideoIds: json("scopeVideoIds").$type<string[]>(),
  // The engine session this chat maps to (one per chat). Lets any request — a
  // follow-up after a restart, a resume from a reload — find the run.
  engineSessionId: varchar("engineSessionId", { length: 64 }),
  // Binds the chat's latest user message to the exact engine run answering it
  // ({messageId, sessionId, state, afterSeq}; see TurnAnchor in
  // lib/ambient/session-map.ts). Resume replays that run, never "the engine's
  // latest run". Previously both of these lived in Redis.
  turnAnchor: json("turnAnchor"),
});

export type Chat = InferSelectModel<typeof chat>;

export const message = pgTable("Message_v2", {
  attachments: json("attachments").notNull(),
  chatId: uuid("chatId")
    .notNull()
    .references(() => chat.id),
  createdAt: timestamp("createdAt").notNull(),
  id: uuid("id").primaryKey().notNull().defaultRandom(),
  // Per-message metadata (e.g. the engine's run usage for the cost card).
  // Nullable so existing rows and messages without metadata are unaffected.
  metadata: json("metadata"),
  parts: json("parts").notNull(),
  role: varchar("role").notNull(),
});

export type DBMessage = InferSelectModel<typeof message>;

export const vote = pgTable(
  "Vote_v2",
  {
    chatId: uuid("chatId")
      .notNull()
      .references(() => chat.id),
    isUpvoted: boolean("isUpvoted").notNull(),
    messageId: uuid("messageId")
      .notNull()
      .references(() => message.id),
  },
  (table) => ({
    pk: primaryKey({ columns: [table.chatId, table.messageId] }),
  })
);

export type Vote = InferSelectModel<typeof vote>;

export const document = pgTable(
  "Document",
  {
    content: text("content"),
    createdAt: timestamp("createdAt").notNull(),
    id: uuid("id").notNull().defaultRandom(),
    kind: varchar("text", { enum: ["text", "code", "image", "sheet"] })
      .notNull()
      .default("text"),
    title: text("title").notNull(),
    userId: uuid("userId")
      .notNull()
      .references(() => user.id),
  },
  (table) => ({
    pk: primaryKey({ columns: [table.id, table.createdAt] }),
  })
);

export type Document = InferSelectModel<typeof document>;

export const suggestion = pgTable(
  "Suggestion",
  {
    createdAt: timestamp("createdAt").notNull(),
    description: text("description"),
    documentCreatedAt: timestamp("documentCreatedAt").notNull(),
    documentId: uuid("documentId").notNull(),
    id: uuid("id").notNull().defaultRandom(),
    isResolved: boolean("isResolved").notNull().default(false),
    originalText: text("originalText").notNull(),
    suggestedText: text("suggestedText").notNull(),
    userId: uuid("userId")
      .notNull()
      .references(() => user.id),
  },
  (table) => ({
    documentRef: foreignKey({
      columns: [table.documentId, table.documentCreatedAt],
      foreignColumns: [document.id, document.createdAt],
    }),
    pk: primaryKey({ columns: [table.id] }),
  })
);

export type Suggestion = InferSelectModel<typeof suggestion>;

export const stream = pgTable(
  "Stream",
  {
    chatId: uuid("chatId").notNull(),
    createdAt: timestamp("createdAt").notNull(),
    id: uuid("id").notNull().defaultRandom(),
  },
  (table) => ({
    chatRef: foreignKey({
      columns: [table.chatId],
      foreignColumns: [chat.id],
    }),
    pk: primaryKey({ columns: [table.id] }),
  })
);

export type Stream = InferSelectModel<typeof stream>;

// Usage counters for quotas (lib/quota.ts): one row per subject, bucket and
// window. `subject` is "user:<id>" or "ip:<address>"; `window` names the fixed
// window, e.g. "2026-12-08". Rows past `expiresAt` are dead and get deleted.
export const quotaUsage = pgTable(
  "QuotaUsage",
  {
    bucket: varchar("bucket", { length: 32 }).notNull(),
    count: integer("count").notNull().default(0),
    expiresAt: timestamp("expiresAt").notNull(),
    subject: varchar("subject", { length: 128 }).notNull(),
    window: varchar("window", { length: 32 }).notNull(),
  },
  (table) => ({
    pk: primaryKey({ columns: [table.subject, table.bucket, table.window] }),
  })
);

// "Request a dataset" (Library): what a signed-in person asked to have added.
export const datasetRequest = pgTable("DatasetRequest", {
  createdAt: timestamp("createdAt").notNull().defaultNow(),
  id: uuid("id").primaryKey().notNull().defaultRandom(),
  name: varchar("name", { length: 120 }).notNull(),
  reason: text("reason").notNull().default(""),
  url: varchar("url", { length: 500 }).notNull().default(""),
  userId: uuid("userId")
    .notNull()
    .references(() => user.id),
});

export type DatasetRequest = InferSelectModel<typeof datasetRequest>;

// Personal access tokens (lib/mcp/token.ts): what a member gives an MCP client.
// Only the SHA-256 of a token is kept; `hint` is its first few characters, to
// tell tokens apart in a list. A revoked token keeps its row.
export const accessToken = pgTable("AccessToken", {
  createdAt: timestamp("createdAt").notNull().defaultNow(),
  hint: varchar("hint", { length: 16 }).notNull(),
  id: uuid("id").primaryKey().notNull().defaultRandom(),
  lastUsedAt: timestamp("lastUsedAt"),
  name: varchar("name", { length: 80 }).notNull(),
  revokedAt: timestamp("revokedAt"),
  tokenHash: varchar("tokenHash", { length: 64 }).notNull().unique(),
  userId: uuid("userId")
    .notNull()
    .references(() => user.id),
});

export type AccessToken = InferSelectModel<typeof accessToken>;

// A page of moments an agent picked and grouped, opened by its link (/r/<id>).
// The id is random and is the only way to find the page.
export const resultPage = pgTable("ResultPage", {
  content: json("content").$type<ResultContent>().notNull(),
  createdAt: timestamp("createdAt").notNull().defaultNow(),
  id: varchar("id", { length: 32 }).primaryKey().notNull(),
  title: varchar("title", { length: 120 }).notNull(),
  tokenId: uuid("tokenId"),
  updatedAt: timestamp("updatedAt").notNull().defaultNow(),
  userId: uuid("userId")
    .notNull()
    .references(() => user.id),
  // Who may open it: "private", "members" or "link" (lib/results/visibility.ts).
  // Pages from before this setting stay open by link; new ones start private.
  visibility: varchar("visibility", { length: 16 }).notNull().default("link"),
});

export type ResultPage = InferSelectModel<typeof resultPage>;

// What someone said about one item on a results page: a short verdict the page
// chose ("agree", "fail", ...) and an optional comment. One row for each person
// and item; saying something new replaces what they said before.
export const resultFeedback = pgTable(
  "ResultFeedback",
  {
    comment: text("comment"),
    id: uuid("id").primaryKey().notNull().defaultRandom(),
    itemId: varchar("itemId", { length: 200 }).notNull(),
    pageId: varchar("pageId", { length: 32 })
      .notNull()
      .references(() => resultPage.id, { onDelete: "cascade" }),
    updatedAt: timestamp("updatedAt").notNull().defaultNow(),
    userId: uuid("userId")
      .notNull()
      .references(() => user.id),
    verdict: varchar("verdict", { length: 32 }).notNull(),
  },
  (t) => [
    uniqueIndex("ResultFeedback_page_item_user").on(
      t.pageId,
      t.itemId,
      t.userId
    ),
  ]
);

export type ResultFeedback = InferSelectModel<typeof resultFeedback>;
