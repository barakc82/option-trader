import { Component, OnInit } from '@angular/core';
import { CommonModule } from '@angular/common';
import { StateService } from '../../services/state.service';
import { CandidateProgressEntry, State } from '../../models/state.model';
import { SupervisorState } from '../../models/supervisor_state.model';

type TabId = 'main' | 'progress' | 'recent-trades' | 'random-states' | 'position-initial-states';

interface Tab {
  id: TabId;
  label: string;
  count?: (state: State) => number;
}

const ACTIVE_TAB_STORAGE_KEY = 'state-view-active-tab';

@Component({
  selector: 'app-state-view',
  standalone: true,
  templateUrl: './state-view.component.html',
  styleUrls: ['./state-view.component.scss'],
  imports: [CommonModule]
})
export class StateViewComponent implements OnInit {
  state: State | null = null;
  supervisor_state: SupervisorState | null = null;

  readonly tabs: Tab[] = [
    { id: 'main', label: 'Main' },
    { id: 'progress', label: 'Progress' },
    { id: 'recent-trades', label: 'Recent Trades', count: state => state.fills?.length ?? 0 },
    { id: 'random-states', label: 'Random States', count: state => state.random_states?.length ?? 0 },
    { id: 'position-initial-states', label: 'Position Initial States',
      count: state => state.position_initial_states?.length ?? 0 },
  ];
  activeTab: TabId = this.readStoredTab();

  selectTab(tab: TabId) {
    this.activeTab = tab;
    try {
      localStorage.setItem(ACTIVE_TAB_STORAGE_KEY, tab);
    } catch {
      // Storage unavailable (private window, blocked site data): the tab just isn't remembered.
    }
  }

  private readStoredTab(): TabId {
    try {
      const stored = localStorage.getItem(ACTIVE_TAB_STORAGE_KEY);
      if (this.tabs.some(tab => tab.id === stored)) {
        return stored as TabId;
      }
    } catch {
      // Storage unavailable: start on the main tab.
    }
    return 'main';
  }

  // Index of each right in state.candidate_progress.
  readonly progressRights = [
    { label: 'Calls', index: 0 },
    { label: 'Puts', index: 1 },
  ];

  /** The candidate progress entries of one right, newest first. */
  progressEntries(index: number): CandidateProgressEntry[] {
    return [...(this.state?.candidate_progress?.[index] ?? [])].reverse();
  }

  /** HH:mm of a candidate progress timestamp such as '25/11/26 17:03:42'. */
  progressTime(timestamp: string): string {
    const time = timestamp.split(' ').pop() ?? timestamp;
    return time.split(':').slice(0, 2).join(':');
  }

  constructor(private stateService: StateService) {}

  ngOnInit() {
    this.stateService.state$.subscribe(data => {
      this.state = data;
    });

    this.stateService.fetchState();

    this.stateService.supervisorState$.subscribe(data => {
      this.supervisor_state = data;
    });

    this.stateService.fetchSupervisorState();
  }

  is_supervisor_active()
  {
    if (this.supervisor_state == null)
      return false;

    const now = Math.floor(Date.now() / 1000)
    return now - this.supervisor_state.time < 120;
    }

    has_spy_prices(): boolean {
      return !!this.state?.positions?.some(p => p.spy_price !== undefined);
    }

    has_es_prices(): boolean {
      return !!this.state?.positions?.some(p => p.es_price !== undefined);
    }
    }