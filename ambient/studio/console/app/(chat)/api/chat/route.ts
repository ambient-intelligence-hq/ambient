import { geolocation } from "@vercel/functions";
import {
  convertToModelMessages,
  createUIMessageStream,
  createUIMessageStreamResponse,
  isStepCount,
  streamText,
  toUIMessageStream,
} from "ai";
import { checkBotId } from "botid/server";
import { z } from "zod";
import { auth } from "@/app/(auth)/auth";
import {
  allowedModelIds,
  chatModels,
  DEFAULT_CHAT_MODEL,
  getCapabilities,
  getModelAvailability,
} from "@/lib/ai/models";
import { type RequestHints, systemPrompt } from "@/lib/ai/prompts";
import { getLanguageModel } from "@/lib/ai/providers";
import { createDocument } from "@/lib/ai/tools/create-document";
import { editDocument } from "@/lib/ai/tools/edit-document";
import { getWeather } from "@/lib/ai/tools/get-weather";
import { requestSuggestions } from "@/lib/ai/tools/request-suggestions";
import { updateDocument } from "@/lib/ai/tools/update-document";
import { isProductionEnvironment } from "@/lib/constants";
import {
  deleteChatById,
  getChatById,
  getMessageCountByUserId,
  getMessagesByChatId,
  saveChat,
  saveMessages,
  saveTurnAssistant,
  updateChatTitleById,
  updateMessage,
} from "@/lib/db/queries";
import type { DBMessage } from "@/lib/db/schema";
import { engineScopeFor } from "@/lib/ambient/engine-auth";
import { refusalRetryAfter, runRefusal } from "@/lib/engine-status";
import { ChatbotError } from "@/lib/errors";
import { bucketForQuestion, isLimited, quotaSubject } from "@/lib/quota";
import { takeQuota } from "@/lib/quota-server";
import type { ChatMessage, WaitingStatusData } from "@/lib/types";
import { convertToUIMessages, generateUUID } from "@/lib/utils";
import { generateTitleFromUserMessage } from "../../actions";
import {
  createAgent as createEngineAgent,
  createSession as createEngineSession,
  EngineError,
  getEngineStatus,
  getSession as getEngineSession,
  DEFAULT_AGENT_IDS,
} from "@/lib/ambient/engine";
import type { SessionScope } from "@/lib/ambient/index-types";
import { setChatSession } from "@/lib/ambient/session-map";
import { resolveChatVideoId } from "@/lib/ambient/chat-video";
import { ambientMessageMetadata } from "@/lib/ambient/turn";
import { type PostRequestBody, postRequestBodySchema } from "./schema";

// Agent-definition signature (model|system|mode) -> engine agent id, so a custom
// Studio agent definition is created on the engine once and reused across chats.
const engineAgentForDef = new Map<string, string>();

type AgentDefInput = {
  model?: string;
  system?: string;
  baseUrl?: string;
  apiKey?: string;
};

async function resolveEngineAgentId(
  def: AgentDefInput | undefined,
  mode: "agent" | "fast"
): Promise<string> {
  const overrides = !!(
    def?.model ||
    def?.system ||
    def?.baseUrl ||
    def?.apiKey
  );
  // Vanilla (no overrides) => the engine's built-in default agent for the mode.
  if (!overrides) {
    return DEFAULT_AGENT_IDS[mode];
  }
  // A custom definition => create (and reuse) an engine agent for this exact
  // config + mode. Tools come from the mode, endpoint/model/system from the def.
  const sig = [
    def?.model ?? "",
    def?.system ?? "",
    def?.baseUrl ?? "",
    def?.apiKey ?? "",
    mode,
  ].join("||");
  const cached = engineAgentForDef.get(sig);
  if (cached) {
    return cached;
  }
  const agent = await createEngineAgent({
    model: def?.model || "",
    system: def?.system,
    baseUrl: def?.baseUrl,
    apiKey: def?.apiKey,
    mode,
  });
  engineAgentForDef.set(sig, agent.id);
  return agent.id;
}

// Ambient agent runs (multi-round tool loops + reasoning) routinely exceed a
// minute — clip analysis alone is tens of seconds each. Cap at 1 hour so the
// HTTP stream isn't cut mid-run (the engine run is independent and completes,
// but a cut stream freezes the UI on the last event it received).
export const maxDuration = 3600;

const HEALTH_CHECK_DELAY_MS = 9000;

function isModelStreamActivity(chunk: { type: string }) {
  return !["start", "start-step", "finish-step", "finish", "raw"].includes(
    chunk.type
  );
}

export async function POST(request: Request) {
  let requestBody: PostRequestBody;

  try {
    const json = await request.json();
    requestBody = postRequestBodySchema.parse(json);
  } catch (error) {
    // Say which check failed (e.g. message too long) so the toast is actionable.
    const cause =
      error instanceof z.ZodError ? error.issues[0]?.message : undefined;
    return new ChatbotError("bad_request:api", cause).toResponse();
  }

  // Set once a question has been counted against a quota; called if the
  // request then fails before an answer starts, so a failure costs nothing.
  let refundQuestion: (() => Promise<void>) | null = null;

  try {
    const {
      id,
      message,
      messages,
      selectedChatModel,
      selectedVisibilityType,
      videoId,
      collectionId,
      videoIds,
      ambientMode: ambientModeInput,
      agentDef,
    } = requestBody;

    // Mode is the global top-center toggle now (not part of the agent def).
    const ambientMode: "agent" | "fast" =
      ambientModeInput ?? (selectedChatModel === "fast" ? "fast" : "agent");

    // The video this turn is about. An existing chat is bound to its own video
    // (its engine session was created for it) — use that, not whatever the
    // client currently has selected, so a follow-up can never be answered about
    // a different video than the chat's. A new chat takes the selected video.
    const existingChat = await getChatById({ id });
    const turnVideoId =
      (existingChat ? await resolveChatVideoId(existingChat) : null) ??
      videoId ??
      undefined;
    // Or the videos it covers: a collection, or chosen videos. Recorded on the
    // chat like its video, so a follow-up always runs against the same scope.
    const turnScope: SessionScope | null = existingChat
      ? existingChat.collectionId
        ? { collectionId: existingChat.collectionId, kind: "collection" }
        : existingChat.scopeVideoIds?.length
          ? { kind: "videos", videoIds: existingChat.scopeVideoIds }
          : turnVideoId
            ? { kind: "video", videoId: turnVideoId }
            : null
      : collectionId
        ? { collectionId, kind: "collection" }
        : videoIds?.length
          ? { kind: "videos", videoIds }
          : turnVideoId
            ? { kind: "video", videoId: turnVideoId }
            : null;

    const [botIdResult, session] = await Promise.all([
      checkBotId().catch(() => null),
      auth(),
    ]);

    if (botIdResult?.isBot) {
      return new ChatbotError("forbidden:api").toResponse();
    }

    if (!session?.user) {
      return new ChatbotError("unauthorized:chat").toResponse();
    }

    const chatModel = allowedModelIds.has(selectedChatModel)
      ? selectedChatModel
      : DEFAULT_CHAT_MODEL;

    // Optional per-user message quota. The upstream template hard-coded 10/hour
    // (plus a Redis per-IP limit) — right for a public demo on shared keys, wrong
    // for a self-hosted, bring-your-own-key install. Off unless
    // STUDIO_MAX_MESSAGES_PER_HOUR is set.
    const maxMessagesPerHour = Number(
      process.env.STUDIO_MAX_MESSAGES_PER_HOUR || 0
    );
    if (maxMessagesPerHour > 0) {
      const messageCount = await getMessageCountByUserId({
        differenceInHours: 1,
        id: session.user.id,
      });
      if (messageCount > maxMessagesPerHour) {
        return new ChatbotError("rate_limit:chat").toResponse();
      }
    }

    const isToolApprovalFlow = Boolean(messages);

    // Each new question from someone who is not an admin counts against one
    // quota bucket (lib/quota.ts). Given back below if the question can't start.
    if (existingChat && existingChat.userId !== session.user.id) {
      return new ChatbotError("forbidden:chat").toResponse();
    }
    // The engine refuses questions while an admin has paused it or the server
    // is at its daily spend cap. Say so before anything is counted or saved.
    // If the status can't be read, carry on: the engine has the final say.
    if (message?.role === "user") {
      const engineStatus = await getEngineStatus().catch(() => null);
      const refusal = runRefusal(engineStatus);
      if (engineStatus && refusal) {
        const response = new ChatbotError(
          refusal.kind === "paused" ? "offline:chat" : "rate_limit:chat",
          refusal.message
        ).toResponse();
        const retryAfter = refusalRetryAfter(engineStatus);
        if (retryAfter) {
          response.headers.set("retry-after", String(retryAfter));
        }
        return response;
      }
    }
    if (message?.role === "user" && turnScope && isLimited(session.user.role)) {
      // A follow-up runs in the mode its chat was started in, whatever this
      // request says, so count it as that. Unknown counts as the dearer one.
      let questionMode = ambientMode;
      if (existingChat?.engineSessionId) {
        const started = await getEngineSession(existingChat.engineSessionId)
          .then((s) => s.metadata?.mode)
          .catch(() => null);
        questionMode = started === "fast" ? "fast" : "agent";
      }
      const taken = await takeQuota(
        bucketForQuestion(turnScope.kind, questionMode),
        quotaSubject(session.user.id, null)
      );
      if (!taken.ok) {
        const response = new ChatbotError(
          "rate_limit:chat",
          taken.message
        ).toResponse();
        response.headers.set("retry-after", String(taken.retryAfter));
        return response;
      }
      refundQuestion = taken.refund;
    }

    const chat = existingChat;
    let messagesFromDb: DBMessage[] = [];
    let titlePromise: Promise<string> | null = null;

    if (chat) {
      if (chat.userId !== session.user.id) {
        return new ChatbotError("forbidden:chat").toResponse();
      }
      messagesFromDb = await getMessagesByChatId({ id });
    } else if (message?.role === "user") {
      await saveChat({
        id,
        title: "New chat",
        userId: session.user.id,
        videoId: turnScope?.kind === "video" ? turnScope.videoId : null,
        collectionId:
          turnScope?.kind === "collection" ? turnScope.collectionId : null,
        scopeVideoIds: turnScope?.kind === "videos" ? turnScope.videoIds : null,
        visibility: selectedVisibilityType,
      });
      titlePromise = generateTitleFromUserMessage({ message });
    }

    // Resolve the engine session this chat maps to (created on the chat's first
    // turn), so follow-ups keep the agent's context. It's stored on the chat row,
    // so any request — a follow-up after a restart, another worker, a resume —
    // finds it. Resolved only now: after auth (an unauthenticated request never
    // creates engine sessions) and once the chat row exists to record it on.
    let ambientSessionId: string | undefined = turnScope
      ? (existingChat?.engineSessionId ?? undefined)
      : undefined;
    if (turnScope && !ambientSessionId) {
      // Bind the session to a custom engine agent when the active definition
      // sets a model; otherwise the engine uses its default seeded agent.
      // Only admins may run a custom definition (their own model, system prompt
      // or endpoint). Anyone else gets the engine's default agent for the mode,
      // whatever the request carries.
      let engineAgentId: string;
      try {
        engineAgentId = await resolveEngineAgentId(
          session.user.role === "admin" ? agentDef : undefined,
          ambientMode
        );
      } catch (error) {
        await refundQuestion?.();
        refundQuestion = null;
        // The engine turned the agent definition down (for one, an endpoint
        // host it doesn't allow). Its sentence says what to change.
        if (error instanceof EngineError && error.status === 400) {
          return new ChatbotError(
            "bad_request:api",
            error.engineMessage ?? "The engine refused this agent definition."
          ).toResponse();
        }
        throw error;
      }
      let s: Awaited<ReturnType<typeof createEngineSession>>;
      try {
        s = await createEngineSession(
          turnScope,
          ambientMode,
          engineAgentId,
          engineScopeFor(session.user),
          // Admins may have several answers in progress; everyone else one.
          session.user.role === "admin" ? undefined : session.user.id,
          session.user.id
        );
      } catch (error) {
        // The video or collection isn't there, or isn't one this user may see.
        // Don't leave behind the chat row that was just made for it.
        await refundQuestion?.();
        refundQuestion = null;
        if (error instanceof EngineError && error.status === 404) {
          if (!chat) {
            await deleteChatById({ id });
          }
          return new ChatbotError("not_found:chat").toResponse();
        }
        throw error;
      }
      ambientSessionId = s.id;
      await setChatSession(id, ambientSessionId);
    }

    let uiMessages: ChatMessage[];

    if (isToolApprovalFlow && messages) {
      const dbMessages = convertToUIMessages(messagesFromDb);
      const approvalStates = new Map(
        messages.flatMap(
          (m) =>
            m.parts
              ?.filter(
                (p: Record<string, unknown>) =>
                  p.state === "approval-responded" ||
                  p.state === "output-denied"
              )
              .map((p: Record<string, unknown>) => [
                String(p.toolCallId ?? ""),
                p,
              ]) ?? []
        )
      );
      uiMessages = dbMessages.map((msg) => ({
        ...msg,
        parts: msg.parts.map((part) => {
          if (
            "toolCallId" in part &&
            approvalStates.has(String(part.toolCallId))
          ) {
            return { ...part, ...approvalStates.get(String(part.toolCallId)) };
          }
          return part;
        }),
      })) as ChatMessage[];
    } else {
      uiMessages = [
        ...convertToUIMessages(messagesFromDb),
        message as ChatMessage,
      ];
    }

    const { longitude, latitude, city, country } = geolocation(request);

    const requestHints: RequestHints = {
      city,
      country,
      latitude,
      longitude,
    };

    if (message?.role === "user") {
      await saveMessages({
        messages: [
          {
            attachments: [],
            chatId: id,
            createdAt: new Date(),
            id: message.id,
            metadata: null,
            parts: message.parts,
            role: "user",
          },
        ],
      });
    }

    const modelConfig = chatModels.find((m) => m.id === chatModel);
    const modelCapabilities = await getCapabilities();
    const capabilities = modelCapabilities[chatModel];
    const isReasoningModel = capabilities?.reasoning === true;
    const supportsTools = capabilities?.tools === true;

    const modelMessages = await convertToModelMessages(uiMessages);

    // Heartbeat that keeps the browser's SSE connection alive during idle gaps
    // (a running clip tool or a model prefill emits no message chunks for tens of
    // seconds; without bytes the connection is dropped and the run "freezes").
    // Cleared when the stream ends (onEnd/onError below).
    let keepAliveTimer: ReturnType<typeof setInterval> | undefined;
    const clearKeepAlive = () => {
      if (keepAliveTimer) {
        clearInterval(keepAliveTimer);
        keepAliveTimer = undefined;
      }
    };

    const stream = createUIMessageStream({
      execute: async ({ writer: dataStream }) => {
        const modelName = modelConfig?.name ?? chatModel;
        let hasModelActivity = false;
        let healthCheckTimer: ReturnType<typeof setTimeout> | undefined;

        // Emit a transient heartbeat every 10s for the whole turn.
        keepAliveTimer = setInterval(() => {
          try {
            dataStream.write({
              data: Date.now(),
              transient: true,
              type: "data-keepalive",
            });
          } catch {
            clearKeepAlive();
          }
        }, 10_000);

        const clearHealthCheckTimer = () => {
          if (healthCheckTimer) {
            clearTimeout(healthCheckTimer);
          }
        };

        const writeWaitingStatus = (
          phase: WaitingStatusData["phase"],
          messageText: string
        ) => {
          if (hasModelActivity && phase !== "thinking") {
            return;
          }
          dataStream.write({
            data: {
              message: messageText,
              modelId: chatModel,
              modelName,
              phase,
            },
            transient: true,
            type: "data-waiting-status",
          });
        };

        writeWaitingStatus("waiting", "Waiting...");

        healthCheckTimer = setTimeout(() => {
          getModelAvailability(chatModel)
            .then((availability) => {
              if (availability === "impacted") {
                writeWaitingStatus(
                  "health",
                  `${modelName} may be slow or unavailable right now...`
                );
              } else {
                writeWaitingStatus("still-waiting", "Still waiting...");
              }
            })
            .catch(() => {
              writeWaitingStatus("still-waiting", "Still waiting...");
            });
        }, HEALTH_CHECK_DELAY_MS);

        const markModelActive = () => {
          if (hasModelActivity) {
            return;
          }
          hasModelActivity = true;
          clearHealthCheckTimer();
          writeWaitingStatus("thinking", "Thinking...");
        };

        const stopWaitingStatus = () => {
          hasModelActivity = true;
          clearHealthCheckTimer();
        };

        const result = streamText({
          // Stop reading the engine when the client goes away (reload, navigate).
          // The engine run is independent and keeps going; the next page load
          // resumes it. Without this every reload left an orphaned reader tailing
          // the engine until the run ended.
          abortSignal: request.signal,
          activeTools:
            isReasoningModel && !supportsTools
              ? []
              : [
                  "getWeather",
                  "createDocument",
                  "editDocument",
                  "updateDocument",
                  "requestSuggestions",
                ],
          instructions: systemPrompt({ requestHints, supportsTools }),
          messages: modelMessages,
          model: getLanguageModel(chatModel),
          onAbort() {
            stopWaitingStatus();
          },
          onChunk({ chunk }) {
            if (isModelStreamActivity(chunk)) {
              markModelActive();
            }
          },
          onEnd() {
            stopWaitingStatus();
          },
          onError() {
            stopWaitingStatus();
          },
          providerOptions: {
            ...(modelConfig?.gatewayOrder && {
              gateway: { order: modelConfig.gatewayOrder },
            }),
            ...(modelConfig?.reasoningEffort && {
              openai: { reasoningEffort: modelConfig.reasoningEffort },
            }),
            // Ambient provider: video + engine session context, plus this turn's
            // identity so the provider can bind it to its engine run (turn anchor).
            ambient: {
              videoId: turnVideoId ?? null,
              sessionId: ambientSessionId ?? null,
              mode: ambientMode ?? "agent",
              chatId: id,
              userMessageId: message?.role === "user" ? message.id : undefined,
              engineScope: engineScopeFor(session.user),
            },
          },
          // Our engine runs its own multi-step tool loop; one provider round-trip.
          stopWhen: isStepCount(1),
          telemetry: {
            functionId: "stream-text",
            isEnabled: isProductionEnvironment,
          },
          tools: {
            createDocument: createDocument({
              dataStream,
              modelId: chatModel,
              session,
            }),
            editDocument: editDocument({ dataStream, session }),
            getWeather,
            requestSuggestions: requestSuggestions({
              dataStream,
              modelId: chatModel,
              session,
            }),
            updateDocument: updateDocument({
              dataStream,
              modelId: chatModel,
              session,
            }),
          },
        });

        dataStream.merge(
          toUIMessageStream({
            sendReasoning: isReasoningModel,
            stream: result.stream,
            // Copy the ambient provider's finish metadata (run completion +
            // cumulative usage for the usage card) onto the message.
            messageMetadata: ambientMessageMetadata,
          })
        );

        if (titlePromise) {
          try {
            const title = await titlePromise;
            dataStream.write({ data: title, type: "data-chat-title" });
            updateChatTitleById({ chatId: id, title });
          } catch {
            /* non-fatal */
          }
        }
      },
      generateId: generateUUID,
      onEnd: async ({ messages: finishedMessages }) => {
        clearKeepAlive();
        if (isToolApprovalFlow) {
          await Promise.all(
            finishedMessages.map(async (finishedMsg) => {
              const existingMsg = uiMessages.find(
                (m) => m.id === finishedMsg.id
              );
              if (existingMsg) {
                await updateMessage({
                  id: finishedMsg.id,
                  parts: finishedMsg.parts,
                });
                return;
              }

              await saveMessages({
                messages: [
                  {
                    attachments: [],
                    chatId: id,
                    createdAt: new Date(),
                    id: finishedMsg.id,
                    metadata: finishedMsg.metadata ?? null,
                    parts: finishedMsg.parts,
                    role: finishedMsg.role,
                  },
                ],
              });
            })
          );
        } else {
          // The answer may be partial (the client left mid-run); it's persisted
          // without `runComplete`, so the next load resumes it from the engine.
          for (const currentMessage of finishedMessages) {
            if (currentMessage.role === "assistant") {
              await saveTurnAssistant({
                chatId: id,
                message: {
                  id: currentMessage.id,
                  metadata: currentMessage.metadata ?? null,
                  parts: currentMessage.parts,
                },
              });
            } else {
              await saveMessages({
                messages: [
                  {
                    attachments: [],
                    chatId: id,
                    createdAt: new Date(),
                    id: currentMessage.id,
                    metadata: currentMessage.metadata ?? null,
                    parts: currentMessage.parts,
                    role: currentMessage.role,
                  },
                ],
              });
            }
          }
        }
      },
      onError: (error) => {
        clearKeepAlive();
        if (
          error instanceof Error &&
          error.message?.includes(
            "AI Gateway requires a valid credit card on file to service requests"
          )
        ) {
          return "AI Gateway requires a valid credit card on file to service requests. Please visit https://vercel.com/d?to=%2F%5Bteam%5D%2F%7E%2Fai%3Fmodal%3Dadd-credit-card to add a card and unlock your free credits.";
        }
        return "Oops, an error occurred!";
      },
      originalMessages: isToolApprovalFlow ? uiMessages : undefined,
    });

    return createUIMessageStreamResponse({ stream });
  } catch (error) {
    await refundQuestion?.();
    const vercelId = request.headers.get("x-vercel-id");

    if (error instanceof ChatbotError) {
      return error.toResponse();
    }

    if (
      error instanceof Error &&
      error.message?.includes(
        "AI Gateway requires a valid credit card on file to service requests"
      )
    ) {
      return new ChatbotError("bad_request:activate_gateway").toResponse();
    }

    console.error("Unhandled error in chat API:", error, { vercelId });
    return new ChatbotError("offline:chat").toResponse();
  }
}

export async function DELETE(request: Request) {
  const { searchParams } = new URL(request.url);
  const id = searchParams.get("id");

  if (!id) {
    return new ChatbotError("bad_request:api").toResponse();
  }

  const session = await auth();

  if (!session?.user) {
    return new ChatbotError("unauthorized:chat").toResponse();
  }

  const chat = await getChatById({ id });

  if (chat?.userId !== session.user.id) {
    return new ChatbotError("forbidden:chat").toResponse();
  }

  const deletedChat = await deleteChatById({ id });

  return Response.json(deletedChat, { status: 200 });
}
