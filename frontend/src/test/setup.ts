import '@testing-library/jest-dom/vitest';
import { cleanup } from '@testing-library/react';
import { afterEach } from 'vitest';

Object.defineProperty(HTMLDialogElement.prototype, 'close', {
  configurable: true, value(this: HTMLDialogElement) { this.open = false; },
});

afterEach(cleanup);
