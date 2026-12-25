import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { dismissSimilar, useSimilar } from '../lib/similar'

/** Beside an item the person has just created: what it resembles, each a link
 *  that opens it. It asks nothing and stops nothing. The region is there
 *  before it has anything to say, so that what comes into it is announced. */
export function SimilarExisting({ kind, id }: { kind: 'task' | 'note'; id: string | null }) {
  const { t } = useTranslation()
  const similar = useSimilar(id)
  return (
    <div role="status" className="similar">
      {id && similar && (
        <div className="similar__box">
          <p>{t(kind === 'task' ? 'similar.task' : 'similar.note', { count: similar.length })}</p>
          <ul>
            {similar.map((x) => (
              <li key={x.id}>
                <Link to={`/${kind}s/${x.id}`}>{x.title}</Link>
                {x.state && <span className="hint"> {x.state}</span>}
              </li>
            ))}
          </ul>
          <button type="button" className="btn--ghost" onClick={() => dismissSimilar(id)}>
            {t('common.dismiss')}
          </button>
        </div>
      )}
    </div>
  )
}
