import { act, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import Page from "./page";

vi.mock("../../../components/chat/ChatPage", () => ({
  ChatPage: ({ slug }: { slug: string }) => (
    <div data-testid="chat-page" data-slug={slug} />
  ),
}));

async function renderPage(slug: string) {
  await act(async () => {
    render(<Page params={Promise.resolve({ slug })} />);
    await Promise.resolve();
  });
  return screen.findByTestId("chat-page");
}

describe("/chat/[slug] page", () => {
  it("passes the resolved dynamic slug to ChatPage", async () => {
    const chatPage = await renderPage("clinic-one");
    expect(chatPage).toHaveAttribute("data-slug", "clinic-one");
  });

  it("passes an unknown slug through verbatim without substituting another", async () => {
    const chatPage = await renderPage("no-such-business");
    expect(chatPage).toHaveAttribute("data-slug", "no-such-business");
  });

  it("passes slug strings containing special characters unchanged", async () => {
    const chatPage = await renderPage("my shop/clinic");
    expect(chatPage).toHaveAttribute("data-slug", "my shop/clinic");
  });

  it("renders ChatPage exactly once per route resolution", async () => {
    await renderPage("clinic-one");
    expect(screen.getAllByTestId("chat-page")).toHaveLength(1);
  });
});
