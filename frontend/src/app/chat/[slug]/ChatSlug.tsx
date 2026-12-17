"use client";

import { use } from "react";

import { ChatPage } from "../../../components/chat/ChatPage";

interface ChatSlugProps {
  params: Promise<{ slug: string }>;
}

export function ChatSlug({ params }: ChatSlugProps) {
  const { slug } = use(params);
  return <ChatPage slug={slug} />;
}
