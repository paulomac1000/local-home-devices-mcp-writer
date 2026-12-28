import os, sys
sys.path.insert(0, os.environ['REHEARSAL_STANDARDS_SRC'])
import materialize_exact_artifacts as canonical
canonical.API_ROOT = os.environ['REHEARSAL_API_ROOT']
raise SystemExit(canonical.main())
