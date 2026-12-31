import React from 'react';

interface Props {
  title: string;
  actions?: React.ReactNode;
}

export const PageHeader: React.FC<Props> = ({ title, actions }) => (
  <header className="gs-page-header">
    <h1 className="gs-title-xl">{title}</h1>
    {actions && <div className="gs-page-actions">{actions}</div>}
  </header>
);
