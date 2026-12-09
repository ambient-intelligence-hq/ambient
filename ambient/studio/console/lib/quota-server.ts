import "server-only";

import { addQuotaUse, getQuotaUse, removeQuotaUse } from "@/lib/db/queries";
import {
  type Bucket,
  exhaustedMessage,
  limitFor,
  type QuotaState,
  quotaState,
  retryAfterSeconds,
  windowFor,
} from "@/lib/quota";

type Taken =
  | { ok: true; refund: () => Promise<void> }
  | { ok: false; message: string; retryAfter: number };

const NOTHING_TAKEN: Taken = { ok: true, refund: async () => undefined };

// Count one use of `bucket` for `subject`, or say why not. Call `refund` if
// the thing it was counted for never happened.
export async function takeQuota(
  bucket: Bucket,
  subject: string
): Promise<Taken> {
  const limit = limitFor(bucket);
  if (limit === 0) {
    return NOTHING_TAKEN;
  }
  const now = new Date();
  const { name: window, resetsAt } = windowFor(bucket, now);
  const used = await addQuotaUse({
    bucket,
    expiresAt: resetsAt,
    subject,
    window,
  });
  if (used > limit) {
    return {
      message: exhaustedMessage(bucket, now),
      ok: false,
      retryAfter: retryAfterSeconds(bucket, now),
    };
  }
  return {
    ok: true,
    refund: () => removeQuotaUse({ bucket, subject, window }),
  };
}

// Where `subject` stands on each bucket that has a limit.
export async function quotaStates(
  subject: string,
  buckets: Bucket[]
): Promise<QuotaState[]> {
  const now = new Date();
  const limited = buckets.filter((b) => limitFor(b) > 0);
  return Promise.all(
    limited.map(async (bucket) =>
      quotaState(
        bucket,
        await getQuotaUse({
          bucket,
          subject,
          window: windowFor(bucket, now).name,
        }),
        now
      )
    )
  );
}
