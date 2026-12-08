import type { Metadata } from "next";
import { connection } from "next/server";
import { Suspense } from "react";
import { SpecList } from "@/components/ds";
import {
  Contact,
  LegalPage,
  LegalSection,
} from "@/components/legal/legal-page";
import { listPublicCollections } from "@/lib/ambient/engine";
import type { Collection } from "@/lib/ambient/index-types";
import { operator } from "@/lib/legal";

export const metadata: Metadata = { title: "Attributions — Ambient Studio" };

// Built from what each public collection says about itself, so it is always
// the same as what the collection pages show.
export default function Page() {
  return (
    <Suspense fallback={<div className="min-h-dvh bg-sidebar" />}>
      <Body />
    </Suspense>
  );
}

async function Body() {
  await connection();
  const { contact } = operator();
  let collections: Collection[] = [];
  let failed = false;
  try {
    collections = (await listPublicCollections()).data;
  } catch {
    failed = true;
  }
  collections.sort((a, b) => a.name.localeCompare(b.name));
  return (
    <LegalPage title="Attributions">
      <LegalSection title="The video collections">
        <p>
          The videos on this site come from the sources below and are shown
          under the licences given. Each licence decides what you may do with
          those videos.
        </p>
        {failed ? (
          <p>The list could not be loaded just now. Try again shortly.</p>
        ) : null}
        {!failed && collections.length === 0 ? (
          <p>There are no public collections yet.</p>
        ) : null}
      </LegalSection>
      {collections.map((c) => (
        <LegalSection key={c.id} title={c.name}>
          <SpecList
            items={[
              { k: "Licence", v: c.licence || "Not stated" },
              { k: "Attribution", v: c.attribution || "Not stated" },
              ...(c.source_url
                ? [
                    {
                      k: "Source",
                      v: (
                        <a
                          href={c.source_url}
                          rel="noopener noreferrer nofollow"
                          target="_blank"
                        >
                          {c.source_url}
                        </a>
                      ),
                    },
                  ]
                : []),
            ]}
          />
          <p>
            <a href={`/library/${encodeURIComponent(c.id)}`}>
              Open the collection
            </a>
          </p>
        </LegalSection>
      ))}
      <LegalSection title="Something wrong?">
        <Contact
          contact={contact}
          purpose="If a credit is missing or wrong, or a video should not be here, tell us which one."
        />
      </LegalSection>
    </LegalPage>
  );
}
