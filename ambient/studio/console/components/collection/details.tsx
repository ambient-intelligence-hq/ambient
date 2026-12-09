"use client";

import { ArrowRightIcon } from "lucide-react";
import Link from "next/link";
import { type FormEvent, useState } from "react";
import { toast } from "sonner";
import { CornerBox, Eyebrow, SpecList } from "@/components/ds";
import { askHref } from "@/components/library/labels";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { indexApi } from "@/lib/ambient/index-client";
import type { Collection } from "@/lib/ambient/index-types";

const MAX_QUESTIONS = 10;

// What a collection says about itself: who can see it, what it holds, where it
// came from and under which licence, and a few questions worth asking.
// Everyone reads it; admins edit it below.
export function CollectionAbout({
  collection: c,
  canEdit,
  onSaved,
}: {
  collection: Collection;
  canEdit: boolean;
  onSaved: (next: Collection) => void;
}) {
  const facts = [
    { k: "Licence", v: c.licence },
    { k: "Attribution", v: c.attribution },
    {
      k: "Source",
      v: c.source_url ? (
        <a
          className="break-all underline underline-offset-2 hover:text-foreground"
          href={c.source_url}
          rel="noreferrer"
          target="_blank"
        >
          {c.source_url}
        </a>
      ) : (
        ""
      ),
    },
  ].filter((f) => f.v);
  const empty =
    !c.description && facts.length === 0 && c.sample_questions.length === 0;

  return (
    <div className="grid max-w-5xl items-start gap-5 lg:grid-cols-2">
      <CornerBox className="flex flex-col gap-5 px-5 py-4">
        {empty ? (
          <p className="text-muted-foreground text-sm">
            {canEdit
              ? "Nothing here yet. Describe this collection so people know what they can ask."
              : "This collection has no description yet."}
          </p>
        ) : null}
        {c.description ? (
          <section>
            <Eyebrow>About</Eyebrow>
            <p className="mt-2 whitespace-pre-line text-sm leading-relaxed">
              {c.description}
            </p>
          </section>
        ) : null}
        {c.sample_questions.length ? (
          <section>
            <Eyebrow>Questions to try</Eyebrow>
            <ul className="mt-2 flex flex-col">
              {c.sample_questions.map((q) => (
                <li className="border-line border-t" key={q}>
                  <Link
                    className="flex items-center gap-2 py-2 text-sm text-text-secondary hover:text-foreground"
                    href={askHref(c.id, q)}
                    title="Ask the agent this question"
                  >
                    <span className="min-w-0 flex-1">{q}</span>
                    <ArrowRightIcon className="size-3.5 shrink-0" />
                  </Link>
                </li>
              ))}
            </ul>
          </section>
        ) : null}
        {facts.length ? <SpecList items={facts} /> : null}
      </CornerBox>

      {canEdit ? <DetailsForm collection={c} onSaved={onSaved} /> : null}
    </div>
  );
}

function DetailsForm({
  collection: c,
  onSaved,
}: {
  collection: Collection;
  onSaved: (next: Collection) => void;
}) {
  const [visibility, setVisibility] = useState(c.visibility);
  const [description, setDescription] = useState(c.description);
  const [licence, setLicence] = useState(c.licence);
  const [attribution, setAttribution] = useState(c.attribution);
  const [sourceUrl, setSourceUrl] = useState(c.source_url);
  const [questions, setQuestions] = useState(c.sample_questions.join("\n"));
  const [saving, setSaving] = useState(false);

  const questionList = questions
    .split("\n")
    .map((q) => q.trim())
    .filter(Boolean);
  const tooMany = questionList.length > MAX_QUESTIONS;

  const save = async (e: FormEvent) => {
    e.preventDefault();
    setSaving(true);
    try {
      const next = await indexApi.updateCollection(c.id, {
        attribution,
        description,
        licence,
        sample_questions: questionList,
        source_url: sourceUrl.trim(),
        visibility,
      });
      onSaved(next);
      toast.success(
        next.visibility === "public"
          ? "Saved. Every signed-in user can see this collection."
          : "Saved. Only admins can see this collection."
      );
    } catch (err) {
      toast.error((err as Error).message);
    } finally {
      setSaving(false);
    }
  };

  return (
    <form
      className="flex flex-col gap-4 border border-line bg-panel px-5 py-4"
      onSubmit={save}
    >
      <Eyebrow>Edit details</Eyebrow>

      <Field
        hint={
          visibility === "public"
            ? "Every signed-in user can browse, search and ask about these videos."
            : "Only admins can see this collection and its videos."
        }
        id="col-visibility"
        label="Who can see it"
      >
        <Select
          onValueChange={(v) => setVisibility(v as Collection["visibility"])}
          value={visibility}
        >
          <SelectTrigger className="w-full" id="col-visibility">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="private">Private: admins only</SelectItem>
            <SelectItem value="public">Public: every signed-in user</SelectItem>
          </SelectContent>
        </Select>
      </Field>

      <Field id="col-description" label="Description">
        <Textarea
          id="col-description"
          maxLength={2000}
          onChange={(e) => setDescription(e.target.value)}
          placeholder="What these videos are and what they are good for"
          rows={4}
          value={description}
        />
      </Field>

      <Field
        hint={
          tooMany
            ? `At most ${MAX_QUESTIONS} questions.`
            : "One question per line."
        }
        id="col-questions"
        invalid={tooMany}
        label="Questions to try"
      >
        <Textarea
          aria-invalid={tooMany}
          id="col-questions"
          onChange={(e) => setQuestions(e.target.value)}
          rows={4}
          value={questions}
        />
      </Field>

      <Field id="col-licence" label="Licence">
        <Input
          id="col-licence"
          maxLength={300}
          onChange={(e) => setLicence(e.target.value)}
          placeholder="CC BY 4.0"
          value={licence}
        />
      </Field>

      <Field id="col-attribution" label="Attribution">
        <Input
          id="col-attribution"
          maxLength={300}
          onChange={(e) => setAttribution(e.target.value)}
          placeholder="Who made the videos"
          value={attribution}
        />
      </Field>

      <Field id="col-source" label="Source link">
        <Input
          id="col-source"
          maxLength={500}
          onChange={(e) => setSourceUrl(e.target.value)}
          placeholder="https://"
          type="url"
          value={sourceUrl}
        />
      </Field>

      <div>
        <Button disabled={saving || tooMany} type="submit">
          {saving ? "Saving…" : "Save details"}
        </Button>
      </div>
    </form>
  );
}

function Field({
  id,
  label,
  hint,
  invalid = false,
  children,
}: {
  id: string;
  label: string;
  hint?: string;
  invalid?: boolean;
  children: React.ReactNode;
}) {
  return (
    <div className="flex flex-col gap-1.5">
      <Label htmlFor={id}>{label}</Label>
      {children}
      {hint ? (
        <p
          className={
            invalid ? "text-bad text-xs" : "text-muted-foreground text-xs"
          }
        >
          {hint}
        </p>
      ) : null}
    </div>
  );
}
