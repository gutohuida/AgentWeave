import { Icon } from '@/components/common/Icon'
import { LoadingThread } from '@/components/common/LoadingThread'
import '@/styles/spec-page.css'
import '@/styles/spec-panel-loading.css'

/* The spec side panel while its document loads (mock, `ui-polish-pr-checks-…` FR-5, 2026-12-09):
 * the close control, the loading thread, and a skeleton shaped like the document. Nothing else: no
 * facts banner and no document text until the document is ready. Applying it replaces the
 * `result.status === 'loading'` branch of `SpecPanelContainer`; a document without structure
 * (`SpecPlainDocument`) keeps its banner. */

/** Widths of the summary's lines and of each requirement row's two lines. */
const SUMMARY = ['100%', '94%', '68%']
const REQUIREMENTS = [
  ['86%', '58%'],
  ['78%', '44%'],
  ['90%', '62%'],
  ['72%', '50%'],
]

/**
 * Shown only after `.aw-delayed`'s short wait, so a fast load draws nothing; announced once, by the
 * thread's own `role="status"`, while the skeleton is hidden from assistive technology (P16).
 */
export function SpecPanelLoading({ onClose }: { onClose?: () => void }) {
  return (
    <div className="aw-sp aw-sp-panel h-full min-h-0" data-layout="panel" data-testid="spec-document-panel" aria-busy="true">
      <div className="aw-sp-main aw-spl">
        <div data-testid="spec-document-header" />
        {onClose ? (
          <div className="aw-spl-bar">
            <button data-slot="icon-button" type="button" className="aw-icon-button" data-testid="spec-document-close" onClick={onClose} aria-label="Close document" title="Close document">
              <Icon name="close" size={15} />
            </button>
          </div>
        ) : null}
        <div className="aw-spl-body">
          <div className="aw-spl-skeleton aw-delayed" aria-hidden="true">
            <div className="aw-spl-head">
              <span className="aw-spl-line" style={{ width: '34%', height: 10 }} />
              <span className="aw-spl-line" style={{ width: '88%', height: 20 }} />
              <span className="aw-spl-line" style={{ width: '56%', height: 20 }} />
              <span className="aw-spl-chips">
                <span className="aw-spl-line" style={{ width: 64, height: 16 }} />
                <span className="aw-spl-line" style={{ width: 82, height: 16 }} />
                <span className="aw-spl-line" style={{ width: 54, height: 16 }} />
              </span>
            </div>
            <div className="aw-spl-tabs">
              <span className="aw-spl-line" style={{ width: '100%', height: 26 }} />
            </div>
          </div>
          {/* The one announcement: the thread's own role="status". */}
          <LoadingThread label="Loading specification document" minHeight={112} className="aw-spl-thread" />
          <div className="aw-spl-skeleton aw-delayed" aria-hidden="true">
            <div className="aw-spl-section">
              <span className="aw-spl-line" style={{ width: '22%', height: 11 }} />
              {SUMMARY.map((width, i) => (
                <span key={i} className="aw-spl-line" style={{ width, height: 11 }} />
              ))}
            </div>
            <div className="aw-spl-section">
              <span className="aw-spl-line" style={{ width: '30%', height: 11 }} />
              {REQUIREMENTS.map(([first, second], i) => (
                <div key={i} className="aw-spl-req">
                  <span className="aw-spl-line" style={{ width: 34, height: 14 }} />
                  <span className="aw-spl-req-text">
                    <span className="aw-spl-line" style={{ width: first, height: 11 }} />
                    <span className="aw-spl-line" style={{ width: second, height: 11 }} />
                  </span>
                </div>
              ))}
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}
