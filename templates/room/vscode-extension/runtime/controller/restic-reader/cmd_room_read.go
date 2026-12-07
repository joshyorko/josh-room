// Copyright (c) 2014 Alexander Neumann and Restic contributors.
// Distributed under Restic's BSD-2-Clause license.
package main

import (
	"bytes"
	"context"
	"fmt"
	"path"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/restic/restic/internal/data"
	"github.com/restic/restic/internal/global"
	"github.com/restic/restic/internal/restic"
	"github.com/restic/restic/internal/ui"
	"github.com/spf13/cobra"
)

var roomReadID = regexp.MustCompile("^[0-9a-f]{64}$")

func newRoomReadCommand(gopts *global.Options) *cobra.Command {
	return &cobra.Command{
		Use:    "room-read repository-id snapshot-id tree-id absolute-path max-bytes",
		Hidden: true,
		Args:   cobra.ExactArgs(5),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx, cancel := context.WithTimeout(cmd.Context(), 45*time.Second)
			defer cancel()
			return runRoomRead(ctx, *gopts, args)
		},
	}
}

func runRoomRead(ctx context.Context, opts global.Options, args []string) error {
	for _, id := range args[:3] {
		if !roomReadID.MatchString(id) {
			return fmt.Errorf("room-read requires exact repository, snapshot and tree identifiers")
		}
	}
	name := args[3]
	limit, err := strconv.ParseUint(args[4], 10, 32)
	if err != nil || limit > 2<<20 || len(name) > 4097 || !strings.HasPrefix(name, "/") ||
		name == "/" || path.Clean(name) != name || strings.ContainsAny(name, "\\\x00") {
		return fmt.Errorf("invalid room-read path or byte limit")
	}
	snapshot, err := restic.ParseID(args[1])
	if err != nil {
		return err
	}
	printer := ui.NewProgressPrinter(true, 0, opts.Term)
	ctx, repo, unlock, err := openWithReadLock(ctx, opts, true, printer)
	if err != nil {
		return err
	}
	defer unlock()
	if config := repo.Config(); config.ID != args[0] || config.Version != 2 {
		return fmt.Errorf("room-read repository binding mismatch")
	}
	sn, err := data.LoadSnapshot(ctx, repo, snapshot)
	if err != nil {
		return err
	}
	if sn.Tree == nil || sn.Tree.String() != args[2] {
		return fmt.Errorf("room-read snapshot binding mismatch")
	}
	if err := repo.LoadIndex(ctx, printer); err != nil {
		return err
	}

	var node *data.Node
	parent := *sn.Tree
	parts := strings.Split(name[1:], "/")
	for i, part := range parts {
		size, ok := repo.LookupBlobSize(restic.TreeBlob, parent)
		if !ok || size > 64<<20 {
			return fmt.Errorf("room-read directory exceeds metadata limit")
		}
		tree, err := data.LoadTree(ctx, repo, parent)
		if err != nil {
			return err
		}
		node = nil
		for entry := range tree {
			if entry.Error != nil {
				return entry.Error
			}
			if entry.Node.Name == part {
				if node != nil {
					return fmt.Errorf("room-read directory has duplicate names")
				}
				node = entry.Node
			}
		}
		if node == nil {
			return fmt.Errorf("room-read path not found")
		}
		if i < len(parts)-1 {
			if node.Type != data.NodeTypeDir || node.Subtree == nil {
				return fmt.Errorf("room-read path component is not a directory")
			}
			parent = *node.Subtree
		}
	}

	if node.Type != data.NodeTypeFile || node.Size > limit {
		return fmt.Errorf("room-read requires a regular file within its byte limit")
	}
	var output bytes.Buffer
	output.Grow(int(node.Size))
	for _, id := range node.Content {
		size, ok := repo.LookupBlobSize(restic.DataBlob, id)
		if !ok || size == 0 || uint64(size) > node.Size-uint64(output.Len()) {
			return fmt.Errorf("invalid room-read content size")
		}
		blob, err := repo.LoadBlob(ctx, restic.DataBlob, id, nil)
		if err != nil {
			return err
		}
		if uint(len(blob)) != size || restic.Hash(blob) != id {
			return fmt.Errorf("invalid room-read content")
		}
		output.Write(blob)
	}
	if uint64(output.Len()) != node.Size {
		return fmt.Errorf("incomplete room-read content")
	}
	_, err = opts.Term.OutputRaw().Write(output.Bytes())
	return err
}
