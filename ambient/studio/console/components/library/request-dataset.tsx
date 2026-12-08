"use client";

import { type FormEvent, useCallback, useState } from "react";
import { toast } from "sonner";
import { Field } from "@/components/settings/field";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { parseDatasetRequest, REQUEST_LIMITS } from "@/lib/dataset-request";

const base = process.env.NEXT_PUBLIC_BASE_PATH ?? "";

// "Request a dataset": a signed-in person names a video dataset they would
// like to see in the library. It is stored for the admins to read.
export function RequestDataset() {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const onSubmit = useCallback(async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const form = e.currentTarget;
    const parsed = parseDatasetRequest(
      Object.fromEntries(new FormData(form).entries())
    );
    if (!parsed.ok) {
      setError(parsed.error);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const res = await fetch(`${base}/api/dataset-requests`, {
        body: JSON.stringify(parsed.value),
        headers: { "content-type": "application/json" },
        method: "POST",
      });
      if (!res.ok) {
        const body = await res.json().catch(() => null);
        setError(body?.error ?? "Could not send the request. Try again.");
        return;
      }
      toast.success("Request sent. Thank you.");
      form.reset();
      setOpen(false);
    } catch {
      setError("Could not send the request. Try again.");
    } finally {
      setBusy(false);
    }
  }, []);

  return (
    <Dialog onOpenChange={setOpen} open={open}>
      <DialogTrigger asChild>
        <Button variant="outline">Request a dataset</Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Request a dataset</DialogTitle>
          <DialogDescription>
            Name an open video dataset you would like to search and ask
            questions about here.
          </DialogDescription>
        </DialogHeader>
        <form className="grid gap-4" onSubmit={onSubmit}>
          <Field htmlFor="req-name" label="Dataset name">
            <Input
              id="req-name"
              maxLength={REQUEST_LIMITS.name}
              name="name"
              placeholder="Ego4D"
              required
            />
          </Field>
          <Field
            description="Where it can be downloaded or read about."
            htmlFor="req-url"
            label="Link"
          >
            <Input
              id="req-url"
              maxLength={REQUEST_LIMITS.url}
              name="url"
              placeholder="https://"
              type="url"
            />
          </Field>
          <Field
            description="What you would ask it, or who it would help."
            htmlFor="req-reason"
            label="Why"
          >
            <Textarea
              id="req-reason"
              maxLength={REQUEST_LIMITS.reason}
              name="reason"
              rows={4}
            />
          </Field>
          {error ? (
            <p className="text-bad text-sm" role="alert">
              {error}
            </p>
          ) : null}
          <DialogFooter>
            <Button disabled={busy} type="submit">
              {busy ? "Sending…" : "Send request"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
