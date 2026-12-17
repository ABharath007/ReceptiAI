import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, vi } from "vitest";

afterEach(cleanup);

// jsdom does not implement scrollIntoView; components use it for auto-scroll.
Element.prototype.scrollIntoView = vi.fn();
