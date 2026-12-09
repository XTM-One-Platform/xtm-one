/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

type Size = number | null | undefined;

/**
 * The size the payload notice states. Once loaded, the response's own size:
 * a chained input's row holds only the delta, while the response is the
 * rebuilt prompt.
 */
export function payloadSizeBytes(sizes: { loaded: boolean; metaSize?: Size; envelopeSize?: Size; loadedSize?: Size }): Size {
  const rowSize = sizes.metaSize ?? sizes.envelopeSize;
  return sizes.loaded ? (sizes.loadedSize ?? rowSize) : (rowSize ?? sizes.loadedSize);
}
