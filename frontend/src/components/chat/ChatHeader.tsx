interface ChatHeaderProps {
  name: string;
  industry: string;
}

export function ChatHeader({ name, industry }: ChatHeaderProps) {
  return (
    <header className="flex items-center gap-3 border-b border-zinc-200 bg-white px-4 py-3 dark:border-zinc-800 dark:bg-zinc-950">
      <div
        aria-hidden="true"
        className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-zinc-900 text-sm font-semibold text-white dark:bg-zinc-100 dark:text-zinc-900"
      >
        {name.charAt(0).toUpperCase()}
      </div>
      <div className="min-w-0">
        <h1 className="truncate text-base font-semibold text-zinc-900 dark:text-zinc-50">
          {name}
        </h1>
        <p className="truncate text-xs text-zinc-500 dark:text-zinc-400">
          {industry} · Powered by ReceptiAI
        </p>
      </div>
    </header>
  );
}
