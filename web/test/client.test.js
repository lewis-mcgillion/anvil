import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { URL } from 'node:url';
import { runInNewContext } from 'node:vm';
import ts from 'typescript';

const source = readFileSync(new URL('../src/client.ts', import.meta.url), 'utf8');
const compiled = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText;
// openapi-fetch is only called by dashboardClient, which these tests do not use.
const client = { exports: {}, require: () => ({}), URL };
runInNewContext(compiled, client);
const { apiResource, ApiError } = client.exports;
const message = (status, url) => new ApiError(status, null, null, apiResource(url)).message;

// Issue #539: an error from these routes named the project list.
for (const [url, noun] of [
  ['/v1/runs/0199b167-0000-7000-8000-000000000021/capture-gaps?project_id=p&limit=500', 'capture gap list'],
  ['/v1/projects/p/runs/0199b167-0000-7000-8000-000000000021/capture-gaps', 'capture gap list'],
  ['/v1/projects/p/jobs/0199b167-0000-7000-8000-000000000051', 'export job'],
  ['/v1/projects/p/exports/0199b167-0000-7000-8000-000000000051/archive', 'export archive'],
  ['/v1/projects/p/runs/0199b167-0000-7000-8000-000000000021/watch', 'live updates'],
]) {
  test(`a 403 or 404 from ${url.split('?')[0]} names the ${noun}`, () => {
    assert.equal(message(403, url), `Your key does not have permission to read the ${noun} (runs:read required).`);
    assert.equal(message(404, url), `The ${noun} was not found in this project.`);
  });
}

test('the project list keeps its own 403 and 404 text', () => {
  assert.equal(message(403, '/v1/projects?project_id=p'),
    'Your key does not have permission to list projects (runs:read required).');
  assert.equal(message(404, '/v1/projects?project_id=p'), 'The project-list API is unavailable on this server.');
});
