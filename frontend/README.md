This is a [Next.js](https://nextjs.org) project bootstrapped with [`create-next-app`](https://nextjs.org/docs/app/api-reference/cli/create-next-app).

## Getting Started

First, run the development server:

```bash
npm run dev
# or
yarn dev
# or
pnpm dev
# or
bun dev
```

Open [http://localhost:3000](http://localhost:3000) with your browser to see the result.

Customer chat lives at `/chat/<business-slug>` (e.g. `/chat/my-shop`).

### Local development with the backend

The API client reads `NEXT_PUBLIC_API_BASE_URL` (see `src/lib/api/client.ts`).
For local development, create `frontend/.env.local`:

```bash
NEXT_PUBLIC_API_BASE_URL=http://localhost:8000
```

The backend must also allow the frontend origin via `FRONTEND_ALLOWED_ORIGINS`
in `backend/.env`. Its default already includes `http://localhost:3000` and
`http://127.0.0.1:3000`, so no change is needed for the default setup.
Session cookies are `HttpOnly` and credentials are never stored in
browser storage.

For production, `NEXT_PUBLIC_API_BASE_URL` must point to the deployed backend
origin, and the backend's `FRONTEND_ALLOWED_ORIGINS` must include the deployed
frontend origin (e.g. `https://app.example.com`).

You can start editing the page by modifying `app/page.tsx`. The page auto-updates as you edit the file.

This project uses [`next/font`](https://nextjs.org/docs/app/building-your-application/optimizing/fonts) to automatically optimize and load [Geist](https://vercel.com/font), a new font family for Vercel.

## Learn More

To learn more about Next.js, take a look at the following resources:

- [Next.js Documentation](https://nextjs.org/docs) - learn about Next.js features and API.
- [Learn Next.js](https://nextjs.org/learn) - an interactive Next.js tutorial.

You can check out [the Next.js GitHub repository](https://github.com/vercel/next.js) - your feedback and contributions are welcome!

## Deploy on Vercel

The easiest way to deploy your Next.js app is to use the [Vercel Platform](https://vercel.com/new?utm_medium=default-template&filter=next.js&utm_source=create-next-app&utm_campaign=create-next-app-readme) from the creators of Next.js.

Check out our [Next.js deployment documentation](https://nextjs.org/docs/app/building-your-application/deploying) for more details.
