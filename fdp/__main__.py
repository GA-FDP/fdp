# Copyright 2026 General Atomics
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Make the FDP CLI reachable as ``python -m fdp``.

The console script is ``fdp-cli``. It was ``fdp`` until 0.15.0, but graphviz
ships one of its layout engines at ``bin/fdp`` and conda has no conflict
detection for that: whichever package linked last owned the file. 0.6.0 to
0.14.x kept ``fdp`` by making graphviz a run dependency so link order put us
last. conda-forge does not accept a package that relies on clobbering
another's file, so 0.15.0 adds ``fdp-cli`` and keeps ``fdp`` as a deprecated
alias that warns, and 0.16.0 removes it along with the graphviz dependency.

``python -m fdp`` resolves through the installed package rather than ``PATH``,
so it cannot be shadowed at all. Prefer it in scripts and documentation that
must run in environments carrying the provenance stack.
"""

import sys

from fdp.cli import main

if __name__ == "__main__":
    # argparse derives prog from basename(sys.argv[0]), which is
    # "__main__.py" under -m. Usage and error messages should show something
    # the reader can actually type.
    sys.argv[0] = "python -m fdp"
    main()
