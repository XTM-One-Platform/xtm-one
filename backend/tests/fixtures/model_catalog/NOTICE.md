# Third-party content: LiteLLM model map (test subset)

`litellm_subset.json` holds the `mode` and token-limit fields of the entries of
LiteLLM's `model_prices_and_context_window.json` that the backend tests name.
`tests/conftest.py` installs it as the model catalog (`app/llm/model_catalog.py`)
for every test, so the router's model classification and the token-limit chains
answer as they do in production, without reaching GitHub.

| | |
| --- | --- |
| Used in | `tests/fixtures/model_catalog/litellm_subset.json` |
| Upstream | <https://github.com/BerriAI/litellm> (`model_prices_and_context_window.json`) |
| Licence | MIT (below) |

A test that needs another model adds its entry here, copied from upstream.

```
MIT License

Copyright (c) 2023 Berri AI

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
