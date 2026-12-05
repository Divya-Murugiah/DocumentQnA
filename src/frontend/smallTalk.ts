// Greetings and other small talk are answered here, without searching the
// documents. A greeting in front of a real question is stripped so the
// question still gets searched ("Hi, how many days of study leave?").

type SmallTalkKind = 'greeting' | 'howAreYou' | 'thanks' | 'ack' | 'bye'

const ADDRESSEE = String.raw`(?:\s+(?:there|team|all|everyone|assistant|bot|buddy|friend|again))?`

const PHRASES: Array<{ kind: SmallTalkKind; pattern: string }> = [
  {
    kind: 'greeting',
    pattern: String.raw`(?:good\s+(?:morning|afternoon|evening|day)|g'?day|hi+|hello+|hey+|hiya|heya|howdy|greetings|yo|hola|namaste|vanakkam|morning|afternoon|evening)${ADDRESSEE}`,
  },
  {
    kind: 'howAreYou',
    pattern: String.raw`(?:how\s+are\s+(?:you|u)(?:\s+doing)?(?:\s+today)?|how'?s\s+it\s+going|how\s+do\s+you\s+do|what'?s\s+up|wassup|sup)`,
  },
  {
    kind: 'thanks',
    pattern: String.raw`(?:thank\s+(?:you|u)|thanks?|thx|ty|cheers|much\s+appreciated)(?:\s+(?:so\s+much|a\s+lot|very\s+much))?`,
  },
  {
    kind: 'ack',
    pattern: String.raw`(?:ok(?:ay)?|cool|great|nice|awesome|perfect|got\s+it|i\s+see|alright)`,
  },
  {
    kind: 'bye',
    pattern: String.raw`(?:good\s*bye|bye(?:\s+bye)?|see\s+(?:you|ya)(?:\s+later)?|cya|good\s+night|take\s+care)`,
  },
]

const COMPILED = PHRASES.map(({ kind, pattern }) => ({
  kind,
  regex: new RegExp(`^${pattern}(?=\\s|$)\\s*`),
}))

const normalize = (text: string) =>
  text
    .toLowerCase()
    .replace(/[’`]/g, "'")
    .replace(/[^a-z0-9'\s]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()

// Consume small-talk phrases from the start of the message.
function parse(text: string): { kinds: Set<SmallTalkKind>; rest: string; firstGreeting: string } {
  let rest = normalize(text)
  const kinds = new Set<SmallTalkKind>()
  let firstGreeting = ''

  for (let matched = true; matched && rest; ) {
    matched = false
    for (const { kind, regex } of COMPILED) {
      const match = rest.match(regex)
      if (match) {
        if (kind === 'greeting' && !firstGreeting) firstGreeting = match[0].trim()
        kinds.add(kind)
        rest = rest.slice(match[0].length)
        matched = true
        break
      }
    }
  }
  return { kinds, rest: rest.trim(), firstGreeting }
}

function salutation(greeting: string) {
  const timeOfDay = greeting.match(/^good\s+(morning|afternoon|evening|day)/)
  if (timeOfDay) return `Good ${timeOfDay[1]}!`
  if (/^(?:morning|afternoon|evening)\b/.test(greeting)) return `Good ${greeting.split(' ')[0]}!`
  return 'Hi there!'
}

/**
 * Returns a reply if the whole message is small talk, otherwise null.
 * isStartOfConversation: no question has been asked yet in this chat.
 */
export function getSmallTalkReply(text: string, isStartOfConversation: boolean): string | null {
  const { kinds, rest, firstGreeting } = parse(text)
  if (!kinds.size || rest) return null

  if (kinds.has('bye')) {
    return 'Goodbye! Your chats are saved in this browser, so you can pick up where you left off.'
  }

  const parts: string[] = []
  if (kinds.has('greeting')) {
    parts.push(isStartOfConversation ? salutation(firstGreeting) : 'Hi again!')
  }
  if (kinds.has('howAreYou')) parts.push("I'm doing well, thanks for asking!")
  if (kinds.has('thanks')) parts.push("You're welcome!")
  if (kinds.has('ack') && !kinds.has('thanks')) parts.push('Great!')

  if (isStartOfConversation) {
    parts.push('How are you doing today? I am your document assistant. Upload a document and ask me a question.')
  } else if (kinds.has('greeting') || kinds.has('howAreYou')) {
    parts.push('How are you finding Document QnA? Ask me anything about your documents.')
  } else {
    parts.push("Ask me another question about your documents whenever you're ready.")
  }
  return parts.join(' ')
}

/** "Hi, how many days of study leave?" -> "how many days of study leave?" */
export function stripLeadingSmallTalk(text: string): string {
  const { kinds, rest, firstGreeting } = parse(text)
  // A bare "morning"/"evening" in front of other words is probably part of the
  // question ("morning shift allowance"), not a greeting.
  if (/^(?:morning|afternoon|evening)$/.test(firstGreeting)) return text
  return kinds.size && rest ? rest : text
}
