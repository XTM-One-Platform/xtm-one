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

/**
 * One work item that fails to render never takes the list down (#5983): the
 * boundary catches the error of its own row, logs it, and draws `fallback`
 * (nothing by default) while every other row and the page stay usable. A page
 * boundary would show "Cannot connect to the server" for a render bug.
 * `render` is called inside the boundary, so an error thrown while building
 * the row (not only in a child component) is caught too.
 */
import { Component, type ErrorInfo, type ReactNode } from "react";

function Rendered({ render }: { render: () => ReactNode }) {
  return <>{render()}</>;
}

export class WorkItemRowBoundary extends Component<
  { render: () => ReactNode; fallback?: ReactNode },
  { failed: boolean }
> {
  state = { failed: false };

  static getDerivedStateFromError(): { failed: boolean } {
    return { failed: true };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("A work item failed to render:", error, info);
  }

  render() {
    if (this.state.failed) return this.props.fallback ?? null;
    return <Rendered render={this.props.render} />;
  }
}
