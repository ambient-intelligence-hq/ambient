import "server-only";

import {
  and,
  asc,
  count,
  desc,
  eq,
  gt,
  gte,
  inArray,
  isNull,
  lt,
  sql,
  type SQL,
} from "drizzle-orm";
import { drizzle } from "drizzle-orm/postgres-js";
import postgres from "postgres";
import type { ArtifactKind } from "@/components/chat/artifact";
import type { VisibilityType } from "@/components/chat/visibility-selector";
import { planTurnAssistantSave } from "../ambient/turn";
import { ChatbotError } from "../errors";
import type { ResultContent } from "../mcp/results";
import { generateUUID } from "../utils";
import {
  accessToken,
  type Chat,
  chat,
  type DBMessage,
  type DatasetRequest,
  datasetRequest,
  document,
  message,
  quotaUsage,
  resultFeedback,
  resultPage,
  type Suggestion,
  stream,
  suggestion,
  type User,
  user,
  vote,
} from "./schema";
import { generateHashedPassword } from "./utils";

const client = postgres(process.env.POSTGRES_URL ?? "");
const db = drizzle(client);

export async function getUser(email: string): Promise<User[]> {
  try {
    return await db.select().from(user).where(eq(user.email, email));
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function createUser(email: string, password: string) {
  const hashedPassword = generateHashedPassword(password);

  try {
    return await db.insert(user).values({ email, password: hashedPassword });
  } catch (error) {
    throw new ChatbotError("bad_request:database", {
      cause: error,
    });
  }
}

// Find or create the account for a GitHub sign-in, keyed by GitHub's numeric id.
export async function upsertGithubUser({
  githubId,
  login,
  email,
  name,
  image,
}: {
  githubId: string;
  login: string;
  email?: string | null;
  name?: string | null;
  image?: string | null;
}) {
  // The email column is required and 64 characters wide; GitHub emails can be
  // hidden or longer, so fall back to the account's noreply address.
  const fallback = `${login}@users.noreply.github.com`.slice(-64);
  const safeEmail = email && email.length <= 64 ? email : fallback;
  const values = {
    email: safeEmail,
    githubLogin: login,
    image: image ?? null,
    name: name ?? login,
    updatedAt: new Date(),
  };
  try {
    const [row] = await db
      .insert(user)
      .values({ ...values, emailVerified: Boolean(email), githubId })
      .onConflictDoUpdate({ set: values, target: user.githubId })
      .returning({ email: user.email, id: user.id });
    return row;
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function createGuestUser() {
  const email = `guest-${Date.now()}`;
  const password = generateHashedPassword(generateUUID());

  try {
    return await db.insert(user).values({ email, password }).returning({
      email: user.email,
      id: user.id,
    });
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function saveChat({
  id,
  userId,
  title,
  visibility,
  videoId,
  collectionId,
  scopeVideoIds,
}: {
  id: string;
  userId: string;
  title: string;
  visibility: VisibilityType;
  videoId?: string | null;
  collectionId?: string | null;
  scopeVideoIds?: string[] | null;
}) {
  try {
    return await db.insert(chat).values({
      createdAt: new Date(),
      id,
      title,
      userId,
      videoId: videoId ?? null,
      collectionId: collectionId ?? null,
      scopeVideoIds: scopeVideoIds?.length ? scopeVideoIds : null,
      visibility,
    });
  } catch (error) {
    throw new ChatbotError("bad_request:database", {
      cause: error,
    });
  }
}

// Chat → engine pointers (Chat.engineSessionId / Chat.turnAnchor). Accessed via
// lib/ambient/session-map.ts. Updates are no-ops until the chat row exists.
export async function getChatEnginePointers({ id }: { id: string }) {
  try {
    const [row] = await db
      .select({ engineSessionId: chat.engineSessionId, turnAnchor: chat.turnAnchor })
      .from(chat)
      .where(eq(chat.id, id));
    return row ?? null;
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function setChatEngineSessionId({
  id,
  engineSessionId,
}: {
  id: string;
  engineSessionId: string;
}) {
  try {
    return await db.update(chat).set({ engineSessionId }).where(eq(chat.id, id));
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function setChatTurnAnchor({
  id,
  turnAnchor,
}: {
  id: string;
  turnAnchor: unknown;
}) {
  try {
    return await db.update(chat).set({ turnAnchor }).where(eq(chat.id, id));
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

// Record a chat's video (backfill for chats created before Chat.videoId existed).
// Only fills an empty value: a chat's video never changes once set.
export async function setChatVideoIdIfMissing({
  id,
  videoId,
}: {
  id: string;
  videoId: string;
}) {
  try {
    return await db
      .update(chat)
      .set({ videoId })
      .where(and(eq(chat.id, id), isNull(chat.videoId)));
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function deleteChatById({ id }: { id: string }) {
  try {
    await db.delete(vote).where(eq(vote.chatId, id));
    await db.delete(message).where(eq(message.chatId, id));
    await db.delete(stream).where(eq(stream.chatId, id));

    const [chatsDeleted] = await db
      .delete(chat)
      .where(eq(chat.id, id))
      .returning();
    return chatsDeleted;
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function deleteAllChatsByUserId({ userId }: { userId: string }) {
  try {
    const userChats = await db
      .select({ id: chat.id })
      .from(chat)
      .where(eq(chat.userId, userId));

    if (userChats.length === 0) {
      return { deletedCount: 0 };
    }

    const chatIds = userChats.map((c) => c.id);

    await db.delete(vote).where(inArray(vote.chatId, chatIds));
    await db.delete(message).where(inArray(message.chatId, chatIds));
    await db.delete(stream).where(inArray(stream.chatId, chatIds));

    const deletedChats = await db
      .delete(chat)
      .where(eq(chat.userId, userId))
      .returning();

    return { deletedCount: deletedChats.length };
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function getChatsByUserId({
  id,
  limit,
  startingAfter,
  endingBefore,
}: {
  id: string;
  limit: number;
  startingAfter: string | null;
  endingBefore: string | null;
}) {
  try {
    const extendedLimit = limit + 1;

    const query = (whereCondition?: SQL<unknown>) =>
      db
        .select()
        .from(chat)
        .where(
          whereCondition
            ? and(whereCondition, eq(chat.userId, id))
            : eq(chat.userId, id)
        )
        .orderBy(desc(chat.createdAt))
        .limit(extendedLimit);

    let filteredChats: Chat[] = [];

    if (startingAfter) {
      const [selectedChat] = await db
        .select()
        .from(chat)
        .where(eq(chat.id, startingAfter))
        .limit(1);

      if (!selectedChat) {
        throw new ChatbotError(
          "not_found:database",
          `Chat with id ${startingAfter} not found`
        );
      }

      filteredChats = await query(gt(chat.createdAt, selectedChat.createdAt));
    } else if (endingBefore) {
      const [selectedChat] = await db
        .select()
        .from(chat)
        .where(eq(chat.id, endingBefore))
        .limit(1);

      if (!selectedChat) {
        throw new ChatbotError(
          "not_found:database",
          `Chat with id ${endingBefore} not found`
        );
      }

      filteredChats = await query(lt(chat.createdAt, selectedChat.createdAt));
    } else {
      filteredChats = await query();
    }

    const hasMore = filteredChats.length > limit;

    return {
      chats: hasMore ? filteredChats.slice(0, limit) : filteredChats,
      hasMore,
    };
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function getChatById({ id }: { id: string }) {
  try {
    const [selectedChat] = await db.select().from(chat).where(eq(chat.id, id));
    if (!selectedChat) {
      return null;
    }

    return selectedChat;
  } catch (error) {
    throw new ChatbotError("bad_request:database", {
      cause: error,
    });
  }
}

export async function saveMessages({ messages }: { messages: DBMessage[] }) {
  try {
    return await db.insert(message).values(messages);
  } catch (error) {
    throw new ChatbotError("bad_request:database", {
      cause: error,
    });
  }
}

export async function updateMessage({
  id,
  parts,
}: {
  id: string;
  parts: DBMessage["parts"];
}) {
  try {
    return await db.update(message).set({ parts }).where(eq(message.id, id));
  } catch (error) {
    throw new ChatbotError("bad_request:database", {
      cause: error,
    });
  }
}

// Persist the assistant message for a chat's latest turn, replacing any other
// copy of that turn's answer and never downgrading a complete answer to a
// partial one (rules: planTurnAssistantSave in lib/ambient/turn.ts). The chat
// row is locked for the transaction so racing writers — the original request
// and resumes from a reload / reconnect / second tab — apply one at a time.
// Returns false if the save was skipped.
export async function saveTurnAssistant({
  chatId,
  message: incoming,
}: {
  chatId: string;
  message: Pick<DBMessage, "id" | "parts" | "metadata">;
}): Promise<boolean> {
  try {
    return await db.transaction(async (tx) => {
      await tx
        .select({ id: chat.id })
        .from(chat)
        .where(eq(chat.id, chatId))
        .for("update");
      const rows = await tx
        .select({ id: message.id, role: message.role, metadata: message.metadata })
        .from(message)
        .where(eq(message.chatId, chatId))
        .orderBy(asc(message.createdAt));
      const plan = planTurnAssistantSave(rows, incoming);
      if (plan.skip) {
        return false;
      }
      if (plan.deleteIds.length > 0) {
        await tx
          .delete(vote)
          .where(and(eq(vote.chatId, chatId), inArray(vote.messageId, plan.deleteIds)));
        await tx
          .delete(message)
          .where(and(eq(message.chatId, chatId), inArray(message.id, plan.deleteIds)));
      }
      if (plan.exists) {
        await tx
          .update(message)
          .set({ parts: incoming.parts, metadata: incoming.metadata })
          .where(eq(message.id, incoming.id));
      } else {
        await tx.insert(message).values({
          attachments: [],
          chatId,
          createdAt: new Date(),
          id: incoming.id,
          metadata: incoming.metadata,
          parts: incoming.parts,
          role: "assistant",
        });
      }
      return true;
    });
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function getMessagesByChatId({ id }: { id: string }) {
  try {
    return await db
      .select()
      .from(message)
      .where(eq(message.chatId, id))
      .orderBy(asc(message.createdAt));
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function voteMessage({
  chatId,
  messageId,
  type,
}: {
  chatId: string;
  messageId: string;
  type: "up" | "down";
}) {
  try {
    const [existingVote] = await db
      .select()
      .from(vote)
      .where(and(eq(vote.messageId, messageId)));

    if (existingVote) {
      return await db
        .update(vote)
        .set({ isUpvoted: type === "up" })
        .where(and(eq(vote.messageId, messageId), eq(vote.chatId, chatId)));
    }
    return await db.insert(vote).values({
      chatId,
      isUpvoted: type === "up",
      messageId,
    });
  } catch (error) {
    throw new ChatbotError("bad_request:database", {
      cause: error,
    });
  }
}

export async function getVotesByChatId({ id }: { id: string }) {
  try {
    return await db.select().from(vote).where(eq(vote.chatId, id));
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function saveDocument({
  id,
  title,
  kind,
  content,
  userId,
}: {
  id: string;
  title: string;
  kind: ArtifactKind;
  content: string;
  userId: string;
}) {
  try {
    return await db
      .insert(document)
      .values({
        content,
        createdAt: new Date(),
        id,
        kind,
        title,
        userId,
      })
      .returning();
  } catch (error) {
    throw new ChatbotError("bad_request:database", {
      cause: error,
    });
  }
}

export async function updateDocumentContent({
  id,
  content,
}: {
  id: string;
  content: string;
}) {
  try {
    const docs = await db
      .select()
      .from(document)
      .where(eq(document.id, id))
      .orderBy(desc(document.createdAt))
      .limit(1);

    const [latest] = docs;
    if (!latest) {
      throw new ChatbotError("not_found:database", "Document not found");
    }

    return await db
      .update(document)
      .set({ content })
      .where(and(eq(document.id, id), eq(document.createdAt, latest.createdAt)))
      .returning();
  } catch (error) {
    if (error instanceof ChatbotError) {
      throw error;
    }
    throw new ChatbotError("bad_request:database", {
      cause: error,
    });
  }
}

export async function getDocumentsById({ id }: { id: string }) {
  try {
    const documents = await db
      .select()
      .from(document)
      .where(eq(document.id, id))
      .orderBy(asc(document.createdAt));

    return documents;
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function getDocumentById({ id }: { id: string }) {
  try {
    const [selectedDocument] = await db
      .select()
      .from(document)
      .where(eq(document.id, id))
      .orderBy(desc(document.createdAt));

    return selectedDocument;
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function deleteDocumentsByIdAfterTimestamp({
  id,
  timestamp,
}: {
  id: string;
  timestamp: Date;
}) {
  try {
    await db
      .delete(suggestion)
      .where(
        and(
          eq(suggestion.documentId, id),
          gt(suggestion.documentCreatedAt, timestamp)
        )
      );

    return await db
      .delete(document)
      .where(and(eq(document.id, id), gt(document.createdAt, timestamp)))
      .returning();
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function saveSuggestions({
  suggestions,
}: {
  suggestions: Suggestion[];
}) {
  try {
    return await db.insert(suggestion).values(suggestions);
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function getSuggestionsByDocumentId({
  documentId,
}: {
  documentId: string;
}) {
  try {
    return await db
      .select()
      .from(suggestion)
      .where(eq(suggestion.documentId, documentId));
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function getMessageById({ id }: { id: string }) {
  try {
    return await db.select().from(message).where(eq(message.id, id));
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function deleteMessagesByChatIdAfterTimestamp({
  chatId,
  timestamp,
}: {
  chatId: string;
  timestamp: Date;
}) {
  try {
    const messagesToDelete = await db
      .select({ id: message.id })
      .from(message)
      .where(
        and(eq(message.chatId, chatId), gte(message.createdAt, timestamp))
      );

    const messageIds = messagesToDelete.map(
      (currentMessage) => currentMessage.id
    );

    if (messageIds.length > 0) {
      await db
        .delete(vote)
        .where(
          and(eq(vote.chatId, chatId), inArray(vote.messageId, messageIds))
        );

      return await db
        .delete(message)
        .where(
          and(eq(message.chatId, chatId), inArray(message.id, messageIds))
        );
    }
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function updateChatVisibilityById({
  chatId,
  visibility,
}: {
  chatId: string;
  visibility: "private" | "public";
}) {
  try {
    return await db.update(chat).set({ visibility }).where(eq(chat.id, chatId));
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function updateChatTitleById({
  chatId,
  title,
}: {
  chatId: string;
  title: string;
}) {
  try {
    return await db.update(chat).set({ title }).where(eq(chat.id, chatId));
  } catch {
    // Best effort title update.
  }
}

export async function getMessageCountByUserId({
  id,
  differenceInHours,
}: {
  id: string;
  differenceInHours: number;
}) {
  try {
    const cutoffTime = new Date(
      Date.now() - differenceInHours * 60 * 60 * 1000
    );

    const [stats] = await db
      .select({ count: count(message.id) })
      .from(message)
      .innerJoin(chat, eq(message.chatId, chat.id))
      .where(
        and(
          eq(chat.userId, id),
          gte(message.createdAt, cutoffTime),
          eq(message.role, "user")
        )
      )
      .execute();

    return stats?.count ?? 0;
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function createStreamId({
  streamId,
  chatId,
}: {
  streamId: string;
  chatId: string;
}) {
  try {
    await db
      .insert(stream)
      .values({ chatId, createdAt: new Date(), id: streamId });
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

export async function getStreamIdsByChatId({ chatId }: { chatId: string }) {
  try {
    const streamIds = await db
      .select({ id: stream.id })
      .from(stream)
      .where(eq(stream.chatId, chatId))
      .orderBy(asc(stream.createdAt))
      .execute();

    return streamIds.map(({ id }) => id);
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

// ---- quotas (lib/quota.ts) ---------------------------------------------------

// Count one use and return the new total for the window. One statement, so two
// requests at once can't both read the same count.
export async function addQuotaUse({
  subject,
  bucket,
  window,
  expiresAt,
  amount = 1,
}: {
  subject: string;
  bucket: string;
  window: string;
  expiresAt: Date;
  amount?: number;
}): Promise<number> {
  try {
    const [row] = await db
      .insert(quotaUsage)
      .values({ bucket, count: amount, expiresAt, subject, window })
      .onConflictDoUpdate({
        set: { count: sql`${quotaUsage.count} + ${amount}` },
        target: [quotaUsage.subject, quotaUsage.bucket, quotaUsage.window],
      })
      .returning({ count: quotaUsage.count });
    // Now and then, clear windows that have ended.
    if (Math.random() < 0.02) {
      await db.delete(quotaUsage).where(lt(quotaUsage.expiresAt, new Date()));
    }
    return row?.count ?? amount;
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

// Give a use back, e.g. when the question it was counted for never started.
export async function removeQuotaUse({
  subject,
  bucket,
  window,
  amount = 1,
}: {
  subject: string;
  bucket: string;
  window: string;
  amount?: number;
}): Promise<void> {
  try {
    await db
      .update(quotaUsage)
      .set({ count: sql`greatest(${quotaUsage.count} - ${amount}, 0)` })
      .where(
        and(
          eq(quotaUsage.subject, subject),
          eq(quotaUsage.bucket, bucket),
          eq(quotaUsage.window, window)
        )
      );
  } catch {
    /* best-effort */
  }
}

export async function getQuotaUse({
  subject,
  bucket,
  window,
}: {
  subject: string;
  bucket: string;
  window: string;
}): Promise<number> {
  try {
    const [row] = await db
      .select({ count: quotaUsage.count })
      .from(quotaUsage)
      .where(
        and(
          eq(quotaUsage.subject, subject),
          eq(quotaUsage.bucket, bucket),
          eq(quotaUsage.window, window)
        )
      );
    return row?.count ?? 0;
  } catch (error) {
    throw new ChatbotError("bad_request:database", { cause: error });
  }
}

// ---- "Request a dataset" ---------------------------------------------------
export async function countDatasetRequestsSince(
  userId: string,
  since: Date
): Promise<number> {
  const [row] = await db
    .select({ n: count() })
    .from(datasetRequest)
    .where(
      and(eq(datasetRequest.userId, userId), gte(datasetRequest.createdAt, since))
    );
  return row?.n ?? 0;
}

export async function createDatasetRequest(values: {
  name: string;
  reason: string;
  url: string;
  userId: string;
}): Promise<DatasetRequest> {
  const [row] = await db.insert(datasetRequest).values(values).returning();
  return row;
}

// Newest first, with who asked (GitHub login or email).
export function listDatasetRequests(limit = 200) {
  return db
    .select({
      createdAt: datasetRequest.createdAt,
      id: datasetRequest.id,
      name: datasetRequest.name,
      reason: datasetRequest.reason,
      requestedBy: sql<string>`coalesce(${user.githubLogin}, ${user.email})`,
      url: datasetRequest.url,
    })
    .from(datasetRequest)
    .innerJoin(user, eq(user.id, datasetRequest.userId))
    .orderBy(desc(datasetRequest.createdAt))
    .limit(limit);
}

// ---- personal access tokens -------------------------------------------------
const TOKEN_COLUMNS = {
  createdAt: accessToken.createdAt,
  hint: accessToken.hint,
  id: accessToken.id,
  lastUsedAt: accessToken.lastUsedAt,
  name: accessToken.name,
  revokedAt: accessToken.revokedAt,
};

export async function createAccessToken(values: {
  hint: string;
  name: string;
  tokenHash: string;
  userId: string;
}) {
  const [row] = await db
    .insert(accessToken)
    .values(values)
    .returning(TOKEN_COLUMNS);
  return row;
}

// One person's tokens that still work, newest first.
export function listAccessTokens(userId: string) {
  return db
    .select(TOKEN_COLUMNS)
    .from(accessToken)
    .where(and(eq(accessToken.userId, userId), isNull(accessToken.revokedAt)))
    .orderBy(desc(accessToken.createdAt));
}

// Everyone's working tokens with who owns each (admins).
export function listAllAccessTokens(limit = 500) {
  return db
    .select({
      ...TOKEN_COLUMNS,
      owner: sql<string>`coalesce(${user.githubLogin}, ${user.email})`,
    })
    .from(accessToken)
    .innerJoin(user, eq(accessToken.userId, user.id))
    .where(isNull(accessToken.revokedAt))
    .orderBy(desc(accessToken.createdAt))
    .limit(limit);
}

// Revoke a token. With `userId`, only if it is that person's. Returns whether
// a working token was revoked.
export async function revokeAccessToken(
  id: string,
  userId?: string
): Promise<boolean> {
  const rows = await db
    .update(accessToken)
    .set({ revokedAt: new Date() })
    .where(
      and(
        eq(accessToken.id, id),
        isNull(accessToken.revokedAt),
        userId ? eq(accessToken.userId, userId) : undefined
      )
    )
    .returning({ id: accessToken.id });
  return rows.length > 0;
}

// The working token with this hash and the account it belongs to, or null.
export async function findAccessToken(tokenHash: string) {
  const [row] = await db
    .select({
      githubLogin: user.githubLogin,
      id: accessToken.id,
      lastUsedAt: accessToken.lastUsedAt,
      userId: accessToken.userId,
    })
    .from(accessToken)
    .innerJoin(user, eq(accessToken.userId, user.id))
    .where(
      and(eq(accessToken.tokenHash, tokenHash), isNull(accessToken.revokedAt))
    );
  return row ?? null;
}

export async function touchAccessToken(id: string): Promise<void> {
  try {
    await db
      .update(accessToken)
      .set({ lastUsedAt: new Date() })
      .where(eq(accessToken.id, id));
  } catch {
    /* best-effort */
  }
}

// ---- results pages ----------------------------------------------------------
const RESULT_COLUMNS = {
  createdAt: resultPage.createdAt,
  id: resultPage.id,
  title: resultPage.title,
  updatedAt: resultPage.updatedAt,
  visibility: resultPage.visibility,
};

export async function getResultPage(id: string) {
  const [row] = await db.select().from(resultPage).where(eq(resultPage.id, id));
  return row ?? null;
}

export async function countResultPages(userId: string): Promise<number> {
  const [row] = await db
    .select({ n: count() })
    .from(resultPage)
    .where(eq(resultPage.userId, userId));
  return row?.n ?? 0;
}

export async function createResultPage(values: {
  content: ResultContent;
  id: string;
  title: string;
  tokenId: string | null;
  userId: string;
  visibility: string;
}): Promise<void> {
  await db.insert(resultPage).values(values);
}

// Change who may open a page, only if it is that person's. Leaves updatedAt
// alone: the page's contents did not change.
export async function setResultVisibility(
  id: string,
  userId: string,
  visibility: string
): Promise<boolean> {
  const rows = await db
    .update(resultPage)
    .set({ visibility })
    .where(and(eq(resultPage.id, id), eq(resultPage.userId, userId)))
    .returning({ id: resultPage.id });
  return rows.length > 0;
}

// Replace a page's contents, only if it is that person's. Returns whether
// there was such a page.
export async function replaceResultPage(
  id: string,
  userId: string,
  values: { content: ResultContent; title: string }
): Promise<boolean> {
  const rows = await db
    .update(resultPage)
    .set({ ...values, updatedAt: new Date() })
    .where(and(eq(resultPage.id, id), eq(resultPage.userId, userId)))
    .returning({ id: resultPage.id });
  return rows.length > 0;
}

// One person's pages, newest first.
export function listResultPages(userId: string, limit = 200) {
  return db
    .select(RESULT_COLUMNS)
    .from(resultPage)
    .where(eq(resultPage.userId, userId))
    .orderBy(desc(resultPage.updatedAt))
    .limit(limit);
}

// Everyone's pages with who owns each (admins).
export function listAllResultPages(limit = 500) {
  return db
    .select({
      ...RESULT_COLUMNS,
      owner: sql<string>`coalesce(${user.githubLogin}, ${user.email})`,
    })
    .from(resultPage)
    .innerJoin(user, eq(resultPage.userId, user.id))
    .orderBy(desc(resultPage.updatedAt))
    .limit(limit);
}

// Delete a page. With `userId`, only if it is that person's.
export async function deleteResultPage(
  id: string,
  userId?: string
): Promise<boolean> {
  const rows = await db
    .delete(resultPage)
    .where(
      and(
        eq(resultPage.id, id),
        userId ? eq(resultPage.userId, userId) : undefined
      )
    )
    .returning({ id: resultPage.id });
  return rows.length > 0;
}

// ---- feedback on results pages ----------------------------------------------
export async function saveResultFeedback(values: {
  comment?: string;
  itemId: string;
  pageId: string;
  userId: string;
  verdict: string;
}) {
  const now = new Date();
  await db
    .insert(resultFeedback)
    .values({ ...values, comment: values.comment ?? null, updatedAt: now })
    .onConflictDoUpdate({
      set: {
        comment: values.comment ?? null,
        updatedAt: now,
        verdict: values.verdict,
      },
      target: [
        resultFeedback.pageId,
        resultFeedback.itemId,
        resultFeedback.userId,
      ],
    });
}

// Everything said about a page, newest first. No names: who said it is kept,
// not handed out.
export function listResultFeedback(pageId: string, limit = 2000) {
  return db
    .select({
      comment: resultFeedback.comment,
      itemId: resultFeedback.itemId,
      updatedAt: resultFeedback.updatedAt,
      userId: resultFeedback.userId,
      verdict: resultFeedback.verdict,
    })
    .from(resultFeedback)
    .where(eq(resultFeedback.pageId, pageId))
    .orderBy(desc(resultFeedback.updatedAt))
    .limit(limit);
}
