import { Suspense } from "react";
import type { Metadata } from "next";

import { ChatSlug } from "./ChatSlug";

export const metadata: Metadata = {
  title: "Chat — ReceptiAI",
};

interface PageProps {
  params: Promise<{ slug: string }>;
}

export default function Page({ params }: PageProps) {
  return (
    <Suspense
      fallback={
        <div className="flex h-dvh items-center justify-center bg-zinc-50 dark:bg-zinc-950">
          <div
            className="h-8 w-8 animate-spin rounded-full border-2 border-zinc-300 border-t-zinc-900 dark:border-zinc-700 dark:border-t-zinc-100"
            role="status"
            aria-label="Loading chat"
          />
        </div>
      }
    >
      <ChatSlug params={params} />
    </Suspense>
  );
}
