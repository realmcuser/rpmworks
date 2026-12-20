import React, { useEffect, useState } from 'react';
import { useNavigate, Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Plus, GitBranch, Clock, ArrowRight, Loader2, LayoutGrid, List, Play } from 'lucide-react';
import { fetchProjects, fetchProjectGroups, startBuild, startGroupBuild } from '../services/api';

const ProjectCard = ({ name, description, lastBuild, status, logTail, projectId, lastBuildId, onClick, onBuildNow, isBuilding, t }) => {
  const buildDisabled = isBuilding || status === 'running' || status === 'pending';
  return (
  <div onClick={onClick} className="bg-surface border border-border rounded-xl p-5 hover:border-primary/50 transition-colors group cursor-pointer shadow-lg shadow-black/20 relative">
    <div className="flex justify-between items-start mb-4">
      <div className="p-2 bg-background rounded-lg border border-border group-hover:border-primary/30 transition-colors">
        <GitBranch className="w-6 h-6 text-primary" />
      </div>
      <div className="flex items-center gap-2">
        <span className={`px-2.5 py-1 rounded-full text-xs font-medium ${
          status === 'success' ? 'bg-green-500/10 text-green-400' :
          status === 'failed' ? 'bg-red-500/10 text-red-400' :
          status === 'warning' ? 'bg-orange-500/10 text-orange-400' :
          status === 'running' ? 'bg-yellow-500/10 text-yellow-400' :
          'bg-slate-500/10 text-slate-400'
        }`}>
          {status === 'success' ? t('dashboard.buildPassing') :
           status === 'failed' ? t('dashboard.buildFailed') :
           status === 'warning' ? t('dashboard.buildWarning') :
           status === 'running' ? t('dashboard.building') : t('dashboard.pending')}
        </span>
      </div>
    </div>

    <h3 className="text-lg font-semibold mb-2 group-hover:text-primary transition-colors">{name}</h3>
    <p className="text-text-muted text-sm mb-3 line-clamp-2">{description || t('dashboard.noDescription')}</p>

    {status === 'failed' && logTail && (
      <div className="mb-3" onClick={e => e.stopPropagation()}>
        <pre className="text-xs font-mono bg-red-500/5 border border-red-500/20 rounded-lg p-2 text-red-400/80 overflow-hidden whitespace-pre-wrap break-all line-clamp-3">{logTail}</pre>
        <Link
          to={lastBuildId ? `/projects/${projectId}?build=${lastBuildId}` : `/projects/${projectId}`}
          onClick={e => e.stopPropagation()}
          className="text-xs text-primary/70 hover:text-primary mt-1 inline-block"
        >
          {t('dashboard.viewFullLog')} →
        </Link>
      </div>
    )}

    <button
      onClick={onBuildNow}
      disabled={buildDisabled}
      className="w-full flex items-center justify-center gap-2 px-3 py-2 mb-4 bg-primary/10 hover:bg-primary/20 text-primary rounded-lg text-sm font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed z-10"
    >
      {isBuilding || status === 'running' || status === 'pending'
        ? <Loader2 className="w-4 h-4 animate-spin" />
        : <Play className="w-4 h-4" />}
      {t('project.buildNow')}
    </button>

    <div className="flex items-center justify-between text-xs text-text-muted border-t border-border pt-4">
      <div className="flex items-center gap-2">
        <Clock className="w-4 h-4" />
        <span>{lastBuild || t('dashboard.neverBuilt')}</span>
      </div>
      <ArrowRight className="w-4 h-4 opacity-0 -translate-x-2 group-hover:opacity-100 group-hover:translate-x-0 transition-all text-primary" />
    </div>
  </div>
  );
};

const ProjectListItem = ({ name, description, lastBuild, status, logTail, projectId, lastBuildId, onClick, onBuildNow, isBuilding, t }) => {
  const buildDisabled = isBuilding || status === 'running' || status === 'pending';
  return (
  <div onClick={onClick} className="bg-surface border border-border rounded-xl px-5 py-3 hover:border-primary/50 transition-colors group cursor-pointer shadow-lg shadow-black/20 relative">
    <div className="flex items-center gap-4">
      <div className="p-2 bg-background rounded-lg border border-border group-hover:border-primary/30 transition-colors shrink-0">
        <GitBranch className="w-5 h-5 text-primary" />
      </div>
      <div className="min-w-0 flex-1">
        <div className="flex items-center justify-between gap-4">
          <h3 className="text-base font-semibold group-hover:text-primary transition-colors truncate">{name}</h3>
          <div className="flex items-center gap-2 shrink-0">
            <span className={`px-2.5 py-1 rounded-full text-xs font-medium ${
              status === 'success' ? 'bg-green-500/10 text-green-400' :
              status === 'failed' ? 'bg-red-500/10 text-red-400' :
              status === 'warning' ? 'bg-orange-500/10 text-orange-400' :
              status === 'running' ? 'bg-yellow-500/10 text-yellow-400' :
              'bg-slate-500/10 text-slate-400'
            }`}>
              {status === 'success' ? t('dashboard.buildPassing') :
               status === 'failed' ? t('dashboard.buildFailed') :
               status === 'warning' ? t('dashboard.buildWarning') :
               status === 'running' ? t('dashboard.building') : t('dashboard.pending')}
            </span>
            <button
              onClick={onBuildNow}
              disabled={buildDisabled}
              className="flex items-center gap-1.5 px-2.5 py-1 bg-primary/10 hover:bg-primary/20 text-primary rounded-md text-xs font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed z-10"
            >
              {isBuilding || status === 'running' || status === 'pending'
                ? <Loader2 className="w-3.5 h-3.5 animate-spin" />
                : <Play className="w-3.5 h-3.5" />}
              {t('project.buildNow')}
            </button>
            <ArrowRight className="w-4 h-4 opacity-0 -translate-x-2 group-hover:opacity-100 group-hover:translate-x-0 transition-all text-primary" />
          </div>
        </div>
        <div className="flex items-center justify-between gap-4 mt-1">
          <p className="text-text-muted text-sm truncate">{description || t('dashboard.noDescription')}</p>
          <div className="flex items-center gap-2 text-xs text-text-muted shrink-0">
            <Clock className="w-4 h-4" />
            <span>{lastBuild || t('dashboard.neverBuilt')}</span>
          </div>
        </div>
        {status === 'failed' && logTail && (
          <div className="mt-2" onClick={e => e.stopPropagation()}>
            <pre className="text-xs font-mono bg-red-500/5 border border-red-500/20 rounded-lg px-2.5 py-1.5 text-red-400/80 overflow-hidden whitespace-pre-wrap break-all line-clamp-2">{logTail}</pre>
            <Link
              to={lastBuildId ? `/projects/${projectId}?build=${lastBuildId}` : `/projects/${projectId}`}
              onClick={e => e.stopPropagation()}
              className="text-xs text-primary/70 hover:text-primary mt-0.5 inline-block"
            >
              {t('dashboard.viewFullLog')} →
            </Link>
          </div>
        )}
      </div>
    </div>
  </div>
  );
};

const Dashboard = () => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [projects, setProjects] = useState([]);
  const [groups, setGroups] = useState([]);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState(null);
  const [viewMode, setViewMode] = useState(() => localStorage.getItem('dashboard-view-mode') || 'grid');
  const [buildingIds, setBuildingIds] = useState(new Set());
  const [buildingGroupIds, setBuildingGroupIds] = useState(new Set());
  const [buildError, setBuildError] = useState(null);
  const [groupSkippedWarnings, setGroupSkippedWarnings] = useState({});

  const hasRunning = projects.some(p => p.status === 'running' || p.status === 'pending');

  useEffect(() => {
    if (!hasRunning) return;
    const interval = setInterval(async () => {
      try {
        const projectsData = await fetchProjects();
        setProjects(projectsData);
      } catch (_) {}
    }, 4000);
    return () => clearInterval(interval);
  }, [hasRunning]);

  const handleSetViewMode = (mode) => {
    setViewMode(mode);
    localStorage.setItem('dashboard-view-mode', mode);
  };

  useEffect(() => {
    const loadProjects = async () => {
      try {
        const [projectsData, groupsData] = await Promise.all([
          fetchProjects(),
          fetchProjectGroups()
        ]);
        setProjects(projectsData);
        setGroups(groupsData);
      } catch (err) {
        setError(t('dashboard.loadError'));
      } finally {
        setIsLoading(false);
      }
    };

    loadProjects();
  }, [t]);

  const handleBuildNow = async (e, projectId) => {
    e.stopPropagation();
    setBuildError(null);
    setBuildingIds(prev => new Set(prev).add(projectId));
    try {
      await startBuild(projectId);
      setProjects(prev => prev.map(p => p.id === projectId ? { ...p, status: 'running' } : p));
    } catch (err) {
      console.error("Failed to start build:", err);
      setBuildError(t('project.builds.startFailed'));
    } finally {
      setBuildingIds(prev => {
        const next = new Set(prev);
        next.delete(projectId);
        return next;
      });
    }
  };

  const handleBuildGroup = async (e, groupId, projectIds) => {
    e.stopPropagation();
    setBuildError(null);
    setGroupSkippedWarnings(prev => { const n = {...prev}; delete n[groupId]; return n; });
    setBuildingGroupIds(prev => new Set(prev).add(groupId));
    try {
      const result = await startGroupBuild(groupId);
      const idSet = new Set(projectIds);
      setProjects(prev => prev.map(p => idSet.has(p.id) ? { ...p, status: 'running' } : p));
      if (result.skipped && result.skipped.length > 0) {
        setGroupSkippedWarnings(prev => ({ ...prev, [groupId]: result.skipped }));
      }
    } catch (err) {
      console.error("Failed to start group build:", err);
      setBuildError(err.message || t('project.builds.startFailed'));
    } finally {
      setBuildingGroupIds(prev => {
        const next = new Set(prev);
        next.delete(groupId);
        return next;
      });
    }
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <Loader2 className="w-8 h-8 animate-spin text-primary" />
      </div>
    );
  }

  if (error) {
    return (
      <div className="p-4 bg-red-500/10 border border-red-500/20 rounded-xl text-red-400 text-center">
        {error}
      </div>
    );
  }

  return (
    <div className="space-y-8">
      <div className="flex justify-between items-end">
        <div>
          <h2 className="text-3xl font-bold tracking-tight mb-2">{t('dashboard.title')}</h2>
          <p className="text-text-muted">{t('dashboard.subtitle')}</p>
        </div>
        <div className="flex items-center gap-3">
          <div className="flex items-center bg-surface border border-border rounded-lg p-1">
            <button
              onClick={() => handleSetViewMode('grid')}
              className={`p-1.5 rounded-md transition-colors ${viewMode === 'grid' ? 'bg-primary text-white' : 'text-text-muted hover:text-text'}`}
              title={t('dashboard.gridView')}
            >
              <LayoutGrid className="w-4 h-4" />
            </button>
            <button
              onClick={() => handleSetViewMode('list')}
              className={`p-1.5 rounded-md transition-colors ${viewMode === 'list' ? 'bg-primary text-white' : 'text-text-muted hover:text-text'}`}
              title={t('dashboard.listView')}
            >
              <List className="w-4 h-4" />
            </button>
          </div>
          <button
            onClick={() => navigate('/projects/new')}
            className="bg-primary hover:bg-primary-hover text-white px-4 py-2.5 rounded-lg font-medium flex items-center gap-2 transition-colors shadow-lg shadow-primary/20"
          >
            <Plus className="w-5 h-5" />
            <span>{t('dashboard.newProject')}</span>
          </button>
        </div>
      </div>

      {buildError && (
        <div className="p-3 bg-red-500/10 border border-red-500/20 rounded-lg text-red-400 text-sm">
          {buildError}
        </div>
      )}

      {(() => {
        const ItemComponent = viewMode === 'list' ? ProjectListItem : ProjectCard;

        const renderCard = (project) => (
          <ItemComponent
            key={project.id}
            name={project.name}
            description={project.description}
            status={project.status}
            lastBuild={project.last_build}
            logTail={project.log_tail}
            projectId={project.id}
            lastBuildId={project.last_build_id}
            onClick={() => navigate(`/projects/${project.id}`)}
            onBuildNow={(e) => handleBuildNow(e, project.id)}
            isBuilding={buildingIds.has(project.id)}
            t={t}
          />
        );

        const addPlaceholder = viewMode === 'list' ? (
          <div
            key="add-placeholder"
            onClick={() => navigate('/projects/new')}
            className="border-2 border-dashed border-border rounded-xl px-5 py-3 flex items-center gap-3 text-text-muted hover:text-primary hover:border-primary/50 hover:bg-surface/50 transition-all cursor-pointer group"
          >
            <div className="w-8 h-8 rounded-full bg-surface border border-border flex items-center justify-center group-hover:scale-110 transition-transform shrink-0">
              <Plus className="w-4 h-4" />
            </div>
            <p className="font-medium">{t('dashboard.createNewProject')}</p>
          </div>
        ) : (
          <div
            key="add-placeholder"
            onClick={() => navigate('/projects/new')}
            className="border-2 border-dashed border-border rounded-xl p-5 flex flex-col items-center justify-center text-text-muted hover:text-primary hover:border-primary/50 hover:bg-surface/50 transition-all cursor-pointer group min-h-[240px]"
          >
            <div className="w-12 h-12 rounded-full bg-surface border border-border flex items-center justify-center mb-4 group-hover:scale-110 transition-transform">
              <Plus className="w-6 h-6" />
            </div>
            <p className="font-medium">{t('dashboard.createNewProject')}</p>
          </div>
        );

        const containerClass = viewMode === 'list'
          ? 'flex flex-col gap-3'
          : 'grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6';

        if (groups.length === 0) {
          return (
            <div className={containerClass}>
              {projects.map(renderCard)}
              {addPlaceholder}
            </div>
          );
        }

        const ungrouped = projects.filter(p => !p.group_ids || p.group_ids.length === 0);
        const sections = [
          ...groups.map(group => ({
            key: `group-${group.id}`,
            title: group.name,
            groupId: group.id,
            items: projects.filter(p => p.group_ids && p.group_ids.includes(group.id))
          })),
          { key: 'ungrouped', title: t('dashboard.ungrouped'), items: ungrouped }
        ].filter(section => section.items.length > 0 || section.key === 'ungrouped');

        return (
          <div className="space-y-10">
            {sections.map((section, idx) => {
              const successCount = section.items.filter(p => p.status === 'success').length;
              const total = section.items.length;
              const anyFailed = section.items.some(p => p.status === 'failed');
              const anyWarning = section.items.some(p => p.status === 'warning');
              const allOk = total > 0 && successCount === total;
              const skippedWarning = section.groupId ? groupSkippedWarnings[section.groupId] : null;

              return (
              <div key={section.key}>
                <div className="flex items-center justify-between mb-2">
                  <div className="flex items-center gap-3">
                    <h3 className="text-lg font-semibold text-text-muted">{section.title}</h3>
                    {section.groupId && total > 0 && (
                      <span className={`text-xs font-mono px-2 py-0.5 rounded-full border ${
                        allOk
                          ? 'bg-green-500/10 text-green-400 border-green-500/20'
                          : anyFailed
                          ? 'bg-red-500/10 text-red-400 border-red-500/20'
                          : anyWarning
                          ? 'bg-orange-500/10 text-orange-400 border-orange-500/20'
                          : 'bg-yellow-500/10 text-yellow-400 border-yellow-500/20'
                      }`} title={t('dashboard.groupCompleteness', { count: successCount, total })}>
                        {successCount}/{total} ✓
                      </span>
                    )}
                  </div>
                  {section.groupId && section.items.length > 0 && (
                    <button
                      onClick={(e) => handleBuildGroup(e, section.groupId, section.items.map(p => p.id))}
                      disabled={buildingGroupIds.has(section.groupId)}
                      className="flex items-center gap-2 px-4 py-2 rounded-lg text-sm font-semibold bg-primary hover:bg-primary-hover text-white shadow-lg shadow-primary/20 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
                      title={t('dashboard.buildGroupTitle')}
                    >
                      {buildingGroupIds.has(section.groupId) ? (
                        <Loader2 className="w-4 h-4 animate-spin" />
                      ) : (
                        <Play className="w-4 h-4" />
                      )}
                      <span>{t('dashboard.buildGroup')}</span>
                    </button>
                  )}
                </div>
                {skippedWarning && (
                  <div className="mb-3 flex items-start gap-2 p-3 bg-yellow-500/10 border border-yellow-500/20 rounded-lg text-yellow-400 text-sm">
                    <span className="shrink-0 mt-0.5">⚠</span>
                    <div>
                      <span className="font-medium">{t('dashboard.groupBuildSkipped')}:</span>
                      {' '}{skippedWarning.map(s => `${s.name} (${s.reason})`).join(', ')}
                      <button
                        onClick={() => setGroupSkippedWarnings(prev => { const n = {...prev}; delete n[section.groupId]; return n; })}
                        className="ml-2 opacity-60 hover:opacity-100"
                      >×</button>
                    </div>
                  </div>
                )}
                <div className={containerClass}>
                  {section.items.map(renderCard)}
                  {idx === sections.length - 1 && addPlaceholder}
                </div>
              </div>
              );
            })}
          </div>
        );
      })()}
    </div>
  );
};

export default Dashboard;
