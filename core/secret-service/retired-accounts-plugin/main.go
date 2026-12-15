package main

import (
	"fmt"
	"regexp"
	"strings"

	"github.com/mattermost/mattermost/server/public/model"
	"github.com/mattermost/mattermost/server/public/plugin"
)

type retiredAccounts struct{ plugin.MattermostPlugin }

var mentions = regexp.MustCompile(`(?:^|[^a-zA-Z0-9._-])@([a-zA-Z0-9][a-zA-Z0-9._-]*)`)

// handles lists the usernames one @-word can notify, as Mattermost resolves it: without regard
// to case, and with or without the punctuation that may end a sentence ("@worker1." reaches worker1).
func handles(word string) []string {
	word = strings.ToLower(word)
	names := []string{word}
	for len(word) > 1 && strings.ContainsRune(".-_", rune(word[len(word)-1])) {
		word = word[:len(word)-1]
		names = append(names, word)
	}
	return names
}

func (p *retiredAccounts) check(post *model.Post) string {
	channel, err := p.API.GetChannel(post.ChannelId)
	if err != nil {
		return "Cannot verify message recipients; retry."
	}
	if channel.Type == model.ChannelTypeDirect {
		members, err := p.API.GetChannelMembers(channel.Id, 0, 100)
		if err != nil {
			return "Cannot verify message recipients; retry."
		}
		for _, member := range members {
			user, err := p.API.GetUser(member.UserId)
			if err != nil {
				return "Cannot verify message recipients; retry."
			}
			if user.DeleteAt != 0 {
				return fmt.Sprintf("Account @%s is retired. Try to address the issue yourself", user.Username)
			}
		}
	}
	for _, match := range mentions.FindAllStringSubmatch(post.Message, -1) {
		for _, name := range handles(match[1]) {
			user, err := p.API.GetUserByUsername(name)
			if err == nil && user.DeleteAt != 0 {
				return fmt.Sprintf("Account @%s is retired. Try to address the issue yourself", user.Username)
			}
		}
	}
	return ""
}

func (p *retiredAccounts) MessageWillBePosted(_ *plugin.Context, post *model.Post) (*model.Post, string) {
	return nil, p.check(post)
}

func (p *retiredAccounts) MessageWillBeUpdated(_ *plugin.Context, post, _ *model.Post) (*model.Post, string) {
	if reason := p.check(post); reason != "" {
		return nil, reason
	}
	return post, ""
}

func main() { plugin.ClientMain(&retiredAccounts{}) }
