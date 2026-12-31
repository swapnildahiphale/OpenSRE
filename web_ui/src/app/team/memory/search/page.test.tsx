import { afterEach, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams('q=checkout'),
}));

import MemorySearchPage from './page';

afterEach(() => vi.unstubAllGlobals());

it('shows a failed search as an error, not as "no results"', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => new Response(JSON.stringify({ error: 'Rate limit exceeded' }), { status: 429 })),
  );
  render(<MemorySearchPage />);
  expect(await screen.findByRole('alert')).toHaveProperty(
    'textContent',
    'Could not load memory: Rate limit exceeded',
  );
  expect(screen.queryByText('No similar investigations found')).toBeNull();
});
